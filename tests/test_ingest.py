"""Tests for `--ingest`, the ritual packaged (B4): one command sequences the
stripRatings -> genreMap -> apestrip -> clean --all stages plus the post-state
digest. Ingest sequences; it never re-implements, so these tests pin the
sequencing contract: dry-run default, per-stage logs left in the stage modes'
hands, the single top-level summary pointing into them, and the exit code
carrying any stage failure."""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import lattice.modes.ingest as ingest_mod
from lattice import cli, tui
from lattice.modes.ingest import run_ingest

FIXTURES = Path(__file__).parent / "fixtures" / "library"
FLAC_SRC = FIXTURES / "Aphex Twin" / "Selected Ambient Works" / "01 - Xtal.flac"
MP3_SRC = FIXTURES / "Cursive" / "Domestica" / "01 - The Casualty.mp3"


def _main(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(argv)
    return rc, buf.getvalue()


class _Tree(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "Music"
        album = self.root / "Art" / "Album"
        album.mkdir(parents=True)
        shutil.copy(FLAC_SRC, album / "01.flac")
        # Non-TTY stdin (the per-stage confirm gates must not block discover
        # on a TTY) and an isolated config.json (cli.main resolves the layout
        # from the host config).
        not_tty = mock.patch.object(sys.stdin, "isatty", return_value=False)
        not_tty.start()
        self.addCleanup(not_tty.stop)
        cfg = mock.patch(
            "lattice.config.CONFIG_FILE", str(Path(self._tmp.name) / "config.json")
        )
        cfg.start()
        self.addCleanup(cfg.stop)

    def tearDown(self):
        self._tmp.cleanup()


class IngestDryRunTests(_Tree):
    def test_dry_run_writes_plans_and_summary_not_moves(self):
        rc, out = _main(["--ingest", str(self.root)])
        self.assertEqual(rc, 0)
        # Nothing moved.
        self.assertTrue((self.root / "Art" / "Album" / "01.flac").exists())
        # The per-stage logs exist as [DRY] plans (each stage keeps its own).
        manifest = self.root / "genre_foldermap.manifest.tsv"
        self.assertFalse(manifest.exists())  # dry runs write no manifest
        cleanup = (self.root / "cleanup.log").read_text(encoding="utf-8")
        self.assertIn("CLEANUP RUN START [DRY RUN]", cleanup)
        # The summary points into the stage logs.
        summary = (self.root / "ingest_summary.txt").read_text(encoding="utf-8")
        self.assertIn("Mode: DRY RUN", summary)
        self.assertIn("stripRatings: ok", summary)
        self.assertIn("genreMap: ok", summary)
        self.assertIn("health digest: skipped (dry run", summary)
        self.assertIn("Per-stage records", summary)

    def test_summary_is_the_top_level_record(self):
        rc, _out = _main(["--ingest", str(self.root)])
        summary = (self.root / "ingest_summary.txt").read_text(encoding="utf-8")
        self.assertIn("stripratings.log", summary)
        self.assertIn("genre_foldermap.manifest.tsv", summary)
        self.assertIn("apestrip.log", summary)
        self.assertIn("cleanup.log", summary)


class IngestStripStageTests(unittest.TestCase):
    """The rating strip is staging-scoped by contract: a ritual run strips
    the staging inbox and never the filed library, whose rating tags may be
    the owner's own hand ratings."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "Music"
        filed = self.root / "Art" / "Album"
        filed.mkdir(parents=True)
        shutil.copy(FLAC_SRC, filed / "01.flac")
        inbox = self.root / "Unfiltered" / "New" / "Album"
        inbox.mkdir(parents=True)
        shutil.copy(FLAC_SRC, inbox / "01.flac")
        # Same isolation as _Tree: the staged strip's confirm gate and the
        # dispatch's layout read must not reach the host terminal/config.
        not_tty = mock.patch.object(sys.stdin, "isatty", return_value=False)
        not_tty.start()
        self.addCleanup(not_tty.stop)
        cfg = mock.patch(
            "lattice.config.CONFIG_FILE", str(Path(self._tmp.name) / "config.json")
        )
        cfg.start()
        self.addCleanup(cfg.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def _rating_states(self):
        from lattice.tags import get_all_tags

        rated, clean = [], []
        for p in sorted(self.root.rglob("*.flac")):
            target = rated if get_all_tags(str(p)).rating is not None else clean
            target.append(p)
        return rated, clean

    def test_stage_strips_the_inbox_and_never_the_filed_library(self):
        rc, _out = _main(["--ingest", str(self.root), "--apply"])
        self.assertEqual(rc, 0)
        # genreMap moved both albums during the ritual; the rating states
        # travel with the files: the inbox copy stripped, the filed copy
        # untouched.
        rated, clean = self._rating_states()
        self.assertEqual(len(rated), 1, [str(p) for p in rated])
        self.assertEqual(len(clean), 1, [str(p) for p in clean])
        self.assertTrue((self.root / "Unfiltered" / "stripratings.log").exists())

    def test_staging_disabled_skips_the_strip_stage(self):
        rc, _out = _main(["--ingest", str(self.root), "--apply", "--staging", ""])
        self.assertEqual(rc, 0)
        rated, clean = self._rating_states()
        self.assertEqual(len(rated), 2, [str(p) for p in rated])
        self.assertEqual(clean, [])
        self.assertFalse((self.root / "Unfiltered" / "stripratings.log").exists())

    def test_custom_staging_inside_a_protected_root(self):
        (self.root / "Unfiltered").rename(self.root / "Incoming")
        with mock.patch(
            "lattice.config.get_rating_protected_roots", return_value=[str(self.root)]
        ):
            rc, _out = _main(
                ["--ingest", str(self.root), "--apply", "--staging", "Incoming"]
            )
        rated, clean = self._rating_states()
        self.assertEqual(rc, 0)
        self.assertEqual(len(rated), 1)
        self.assertIn("Art", rated[0].parts)
        self.assertEqual(len(clean), 1)
        self.assertTrue((self.root / "Incoming" / "stripratings.log").exists())

    def test_staging_audio_link_cannot_reach_filed_ratings(self):
        filed = self.root / "Art" / "Album" / "01.flac"
        before = filed.read_bytes()
        link = self.root / "Unfiltered" / "New" / "Album" / "02.flac"
        link.symlink_to(filed)
        with (
            mock.patch.object(ingest_mod, "run_genremap", return_value=0),
            mock.patch.object(ingest_mod, "run_apestrip", return_value=0),
            mock.patch.object(ingest_mod, "run_clean", return_value=0),
            mock.patch.object(ingest_mod, "run_health", return_value=0),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(run_ingest(self.root, apply=True, quiet=True), 1)
        self.assertEqual(filed.read_bytes(), before)


class IngestApplyTests(_Tree):
    def test_invalid_staging_refuses_before_any_stage(self):
        (self.root / "Elsewhere").symlink_to(
            self.root / "Art", target_is_directory=True
        )
        for staging in (".", "../sibling", str(self.root), "Art/Album", "Elsewhere"):
            with (
                self.subTest(staging=staging),
                mock.patch.object(ingest_mod, "run_stripratings") as strip,
                mock.patch.object(ingest_mod, "run_genremap") as genremap,
                contextlib.redirect_stderr(io.StringIO()) as err,
            ):
                rc = run_ingest(self.root, apply=True, staging=staging, quiet=True)
                self.assertEqual(rc, 2)
                self.assertIn("--staging", err.getvalue())
                strip.assert_not_called()
                genremap.assert_not_called()
        self.assertFalse((self.root / "ingest_summary.txt").exists())

    def test_invalid_snapshot_refuses_before_any_stage(self):
        malformed = self.root / "broken.tsv"
        malformed.write_bytes(b"\xff")
        for baseline in (self.root / "missing.tsv", malformed):
            with (
                self.subTest(baseline=baseline),
                mock.patch.object(ingest_mod, "run_genremap") as genremap,
                contextlib.redirect_stderr(io.StringIO()) as err,
            ):
                rc = run_ingest(
                    self.root, apply=True, snapshot=str(baseline), quiet=True
                )
                self.assertEqual(rc, 2)
                self.assertIn(str(baseline), err.getvalue())
                genremap.assert_not_called()
        self.assertFalse((self.root / "ingest_summary.txt").exists())

    def test_failed_snapshot_diff_reaches_ingest_exit_status(self):
        baseline = Path(self._tmp.name) / "before.tsv"
        rc, _out = _main(["--snapshot", "--output", str(baseline), str(self.root)])
        self.assertEqual(rc, 0)
        with mock.patch.object(ingest_mod, "diff_snapshot", return_value=2):
            rc, _out = _main(["--ingest", str(self.root), "--baseline", str(baseline)])
        self.assertEqual(rc, 1)
        summary = (self.root / "ingest_summary.txt").read_text()
        self.assertIn("snapshot diff: exit 2", summary)

    def test_apply_runs_the_stages_and_the_digest(self):
        rc, _out = _main(["--ingest", str(self.root), "--apply"])
        self.assertEqual(rc, 0)
        # The genreMap stage moved the album under its genre; the clean stage
        # ran (its APPLY log exists); the digest ran after.

        moved = self.root / "Electronic" / "Art" / "Album" / "01.flac"
        self.assertTrue(moved.exists(), "the genreMap stage did not move the album")
        cleanup = (self.root / "cleanup.log").read_text(encoding="utf-8")
        self.assertIn("CLEANUP RUN START [APPLY]", cleanup)
        digest = self.root / "ingest_health.txt"
        self.assertTrue(digest.exists())
        self.assertIn("LIBRARY HEALTH DIGEST", digest.read_text(encoding="utf-8"))
        summary = (self.root / "ingest_summary.txt").read_text(encoding="utf-8")
        self.assertIn("Mode: APPLY", summary)
        self.assertNotIn("declined", summary)

    def test_snapshot_baseline_produces_a_diff_report(self):
        baseline = Path(self._tmp.name) / "before.tsv"
        rc, _out = _main(["--snapshot", "--output", str(baseline), str(self.root)])
        self.assertEqual(rc, 0)
        rc, _out = _main(
            ["--ingest", str(self.root), "--apply", "--baseline", str(baseline)]
        )
        self.assertEqual(rc, 0)
        diff = self.root / "ingest_diff.txt"
        self.assertTrue(diff.exists())
        # The ritual moved the album, so the diff sees it.
        text = diff.read_text(encoding="utf-8")
        self.assertIn("MOVED", text)

    def test_json_summary_ends_the_run(self):
        rc, out = _main(["--ingest", str(self.root), "--json"])
        self.assertEqual(rc, 0)
        doc = json.loads(out[out.index("{") :])
        self.assertEqual(doc["mode"], "ingest")
        self.assertTrue(doc["dry_run"])
        self.assertIn("stripRatings", doc["counts"]["stages"])
        self.assertIn("genreMap", doc["counts"]["stages"])

    def test_json_summary_carries_the_log_pointers(self):
        rc, out = _main(["--ingest", str(self.root), "--json"])
        self.assertEqual(rc, 0)
        doc = json.loads(out[out.index("{") :])
        logs = doc["counts"]["logs"]
        self.assertIn("cleanup.log", logs["clean"])
        self.assertIn("apestrip.log", logs["apestrip"])


class IngestStdoutSummaryTests(_Tree):
    """--output - streams the summary to stdout. A bare Path("-") summary
    used to write a literal '-' file into the caller's cwd and anchor the
    health/diff sidecars to Path("-").parent — the current directory."""

    def _run_in_cwd(self, argv):
        old = os.getcwd()
        scratch = Path(self._tmp.name) / "cwd"
        scratch.mkdir()
        os.chdir(scratch)
        try:
            return _main(argv), scratch
        finally:
            os.chdir(old)

    def test_output_dash_streams_the_summary_and_litters_nothing(self):
        (rc, out), scratch = self._run_in_cwd(
            ["--ingest", str(self.root), "--output", "-"]
        )
        self.assertEqual(rc, 0)
        self.assertIn("INGEST SUMMARY", out)
        self.assertIn("Per-stage records", out)
        self.assertFalse((scratch / "-").exists(), "littered a '-' file in cwd")
        self.assertFalse((self.root / "ingest_summary.txt").exists())

    def test_output_dash_json_keeps_stdout_machine_clean(self):
        (rc, out), scratch = self._run_in_cwd(
            ["--ingest", str(self.root), "--output", "-", "--json"]
        )
        self.assertEqual(rc, 0)
        doc = json.loads(out[out.index("{") :])
        self.assertEqual(doc["mode"], "ingest")
        self.assertEqual(doc["counts"]["summary"], "-")
        self.assertNotIn("INGEST SUMMARY", out)
        self.assertFalse((scratch / "-").exists(), "littered a '-' file in cwd")

    def test_apply_anchors_sidecars_to_the_root_not_the_summary(self):
        summary = Path(self._tmp.name) / "summary.txt"
        rc, _out = _main(
            ["--ingest", str(self.root), "--apply", "--output", str(summary)]
        )
        self.assertEqual(rc, 0)
        self.assertTrue(summary.exists())
        # The digest lives beside the root the ritual ran over, never beside
        # the summary file (the old code used summary_path.parent).
        digest = self.root / "ingest_health.txt"
        self.assertTrue(digest.exists())


class IngestWiringTests(unittest.TestCase):
    def test_tui_entry_and_alias(self):
        sections = {name: items for name, items in tui._MAIN_SECTIONS if name}
        self.assertEqual(
            sections["MAINTENANCE"][-3],
            "Import ritual: stripRatings + genreMap + apestrip + clean (ingest)",
        )
        self.assertEqual(tui._MAIN_ALIASES["ingest"], (4, 9))

    def test_declined_stage_is_recorded_not_fatal(self):
        # _confirm is only consulted on a TTY; force it to decline and pin
        # the recorded-skip contract.
        import sys
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "Music"
            album = root / "Art" / "Album"
            album.mkdir(parents=True)
            shutil.copy(FLAC_SRC, album / "01.flac")
            with (
                mock.patch.object(sys, "stdin", create=True) as fake_stdin,
                # Patch the mode's confirm binding, not builtins.input: on a
                # real TTY vir_tui.confirm is a curses prompt that never
                # touches builtins.input, and the suite would hang.
                mock.patch.object(ingest_mod, "confirm", return_value=False),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                fake_stdin.isatty.return_value = True
                rc = run_ingest(str(root), apply=True)
            self.assertEqual(rc, 0)
            summary = (root / "ingest_summary.txt").read_text(encoding="utf-8")
            self.assertIn("declined by user; skipped", summary)
            # Nothing moved: every stage was declined.
            self.assertTrue((album / "01.flac").exists())


class IngestJsonModeTests(_Tree):
    """--apply --json is a machine shape: no per-stage prompts (a prompt on
    stdout would corrupt the summary; the stripratings convention), and the
    post-state digest describes the tree the ritual actually built
    (Genre/Artist/Album after an applied genreMap stage)."""

    def _patched_stages(self, health, confirm_side_effect=None):
        patches = [
            mock.patch.object(ingest_mod, "run_stripratings", return_value=0),
            mock.patch.object(ingest_mod, "run_genremap", return_value=0),
            mock.patch.object(ingest_mod, "run_apestrip", return_value=0),
            mock.patch.object(ingest_mod, "run_clean", return_value=0),
            mock.patch.object(ingest_mod, "run_health", health),
        ]
        if confirm_side_effect is None:
            patches.append(
                mock.patch.object(
                    ingest_mod,
                    "_confirm",
                    side_effect=AssertionError("prompted under --json"),
                )
            )
        else:
            patches.append(
                mock.patch.object(
                    ingest_mod, "_confirm", side_effect=confirm_side_effect
                )
            )
        return patches

    def test_apply_json_prompts_nothing_and_uses_genre_layout(self):
        health = mock.MagicMock(return_value=0)
        buf = io.StringIO()
        with contextlib.ExitStack() as stack:
            for p in self._patched_stages(health):
                stack.enter_context(p)
            clean = ingest_mod.run_clean
            stack.enter_context(contextlib.redirect_stdout(buf))
            rc = run_ingest(self.root, apply=True, quiet=True, json_mode=True)
        doc = json.loads(buf.getvalue())
        self.assertEqual(rc, 0)
        self.assertFalse(doc["dry_run"])
        self.assertEqual(
            health.call_args.kwargs.get("layout"), "{genre}/{artist}/{album}"
        )
        self.assertEqual(clean.call_args.kwargs["layout"], "{genre}/{artist}/{album}")

    def test_declined_genremap_keeps_the_plain_layout(self):
        health = mock.MagicMock(return_value=0)

        def declining(stage):
            return not stage.startswith("genreMap")

        with contextlib.ExitStack() as stack:
            for p in self._patched_stages(health, confirm_side_effect=declining):
                stack.enter_context(p)
            clean = ingest_mod.run_clean
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            rc = run_ingest(self.root, apply=True, quiet=True)
        self.assertEqual(rc, 0)
        self.assertEqual(health.call_args.kwargs.get("layout"), "{artist}/{album}")
        self.assertEqual(clean.call_args.kwargs["layout"], "{artist}/{album}")


if __name__ == "__main__":
    unittest.main()
