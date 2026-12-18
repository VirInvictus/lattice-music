"""Tests for `--json`, `--output -`, and `--fail-on-findings` (B2): the
machine shapes. The .txt report stays the default; --json replaces it with the
uniform envelope ({mode, root, findings, payload}) for stats and the
tag-reading audits, and ends a write mode with a JSON run summary; exit-code
discipline holds (refusals 2, findings gate 1 only under --fail-on-findings,
default 0)."""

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

import lattice.modes.integrity as integrity_mod
from lattice import tui
from lattice.config import DEFAULT_HEALTH_OUTPUT

from lattice import cli

FIXTURES = Path(__file__).parent / "fixtures" / "library"
MP3_SRC = FIXTURES / "Cursive" / "Domestica" / "01 - The Casualty.mp3"


def _main(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(argv)
    return rc, buf.getvalue()


class JsonReportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "Music"
        album = self.root / "Art" / "Album"
        album.mkdir(parents=True)
        shutil.copy(
            FIXTURES / "Aphex Twin" / "Selected Ambient Works" / "01 - Xtal.flac",
            album / "01.flac",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, mode_args, out="out.json"):
        out_path = Path(self._tmp.name) / out
        rc, _out = _main(
            [*mode_args, "--json", "--output", str(out_path), str(self.root)]
        )
        return rc, json.loads(out_path.read_text(encoding="utf-8"))

    def test_stats_json_envelope(self):
        rc, doc = self._run(["--stats"])
        self.assertEqual(rc, 0)
        self.assertEqual(doc["mode"], "stats")
        self.assertEqual(doc["findings"], 0)
        self.assertEqual(doc["payload"]["total_files"], 1)
        self.assertIn(".flac", doc["payload"]["formats"])

    def test_tag_audit_json(self):
        rc, doc = self._run(["--auditTags"])
        self.assertEqual(rc, 0)
        self.assertEqual(doc["mode"], "tag_audit")
        # The fixture track has a complete tag block, so no findings.
        self.assertEqual(doc["findings"], 0)
        self.assertEqual(doc["payload"]["items"], [])

    def test_health_score_json(self):
        rc, doc = self._run(["--healthScore"])
        self.assertEqual(rc, 0)
        self.assertEqual(doc["mode"], "health_score")
        self.assertIn("flagged", doc["payload"])

    def test_json_to_stdout_pipes(self):
        rc, out = _main(["--stats", "--json", "--output", "-", str(self.root)])
        self.assertEqual(rc, 0)
        doc = json.loads(out)
        self.assertEqual(doc["mode"], "stats")

    def test_fail_on_findings_gates_exit(self):
        # The fixture album is missing nothing, so force a finding: a
        # bitrate floor above the file's real bitrate makes the audit find one.
        rc, _ = _main(
            [
                "--auditBitrate",
                "--min-bitrate",
                "9999",
                "--fail-on-findings",
                "--output",
                str(Path(self._tmp.name) / "br.txt"),
                str(self.root),
            ]
        )
        self.assertEqual(rc, 1)
        # Default stays 0 on the same findings.
        rc, _ = _main(
            [
                "--auditBitrate",
                "--min-bitrate",
                "9999",
                "--output",
                str(Path(self._tmp.name) / "br2.txt"),
                str(self.root),
            ]
        )
        self.assertEqual(rc, 0)

    def test_json_refused_for_unsupported_mode(self):
        rc, _out = _main(["--library", "--json", str(self.root)])
        self.assertEqual(rc, 2)

    def test_fail_on_findings_refused_for_non_audit(self):
        rc, _out = _main(["--stats", "--fail-on-findings", str(self.root)])
        self.assertEqual(rc, 2)


class MissingRootExitClassTests(unittest.TestCase):
    """A library root that does not exist is a usage error (exit 2, one clean
    line on stderr), never a confident-looking empty report on stdout with
    exit 0: that made a typo'd root indistinguishable from an empty library
    and handed --fail-on-findings a false green. An existing root with zero
    audio keeps the true empty report (exit 0)."""

    def _main_both(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_missing_root_is_exit_2_on_stderr(self):
        missing = "/tmp/lattice-no-such-root-xyz"
        rc, out, err = self._main_both(["--stats", missing])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn(missing, err)
        self.assertIn("does not exist", err)

    def test_missing_root_refuses_a_write_mode_too(self):
        rc, _out, err = self._main_both(
            ["--stripRatings", "/tmp/lattice-no-such-root-xyz", "--apply"]
        )
        self.assertEqual(rc, 2)
        self.assertIn("does not exist", err)

    def test_repeated_roots_name_every_missing_path(self):
        rc, _out, err = self._main_both(
            [
                "--stats",
                "--root",
                "/tmp/lattice-no-such-a",
                "--root",
                "/tmp/lattice-no-such-b",
            ]
        )
        self.assertEqual(rc, 2)
        self.assertIn("/tmp/lattice-no-such-a", err)
        self.assertIn("/tmp/lattice-no-such-b", err)

    def test_existing_root_with_zero_audio_stays_exit_0(self):
        with tempfile.TemporaryDirectory() as td:
            rc, out, err = self._main_both(["--stats", td])
            self.assertEqual(rc, 0)
            self.assertIn("No audio", out)
            self.assertEqual(err, "")


class CliContractRefusalTests(unittest.TestCase):
    """The surface contract (AGENTS.md): a user-input error is one clean
    line on stderr and exit 2, never a raw traceback or a help dump. All
    three shapes here escaped as tracebacks or help output before the
    v6.8.9 guard in cli.main."""

    FIXTURE = str(Path(__file__).parent / "fixtures" / "library")

    def _main_both(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_blank_diff_refuses_like_where_and_revert(self):
        # --diff "$SNAP" with SNAP unset used to print the whole help index
        # on stdout with nothing on stderr.
        rc, out, err = self._main_both(["--diff", "", self.FIXTURE])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("blank --diff", err)

    def test_bad_layout_is_a_clean_refusal(self):
        rc, _out, err = self._main_both(
            ["--auditStrays", self.FIXTURE, "--layout", "bad"]
        )
        self.assertEqual(rc, 2)
        self.assertIn("error: layout", err)
        self.assertNotIn("Traceback", err)

    def test_directory_output_path_is_a_clean_refusal(self):
        rc, _out, err = self._main_both(
            ["--stats", self.FIXTURE, "--output", tempfile.gettempdir()]
        )
        self.assertEqual(rc, 2)
        self.assertNotIn("Traceback", err)
        self.assertIn("error:", err)


class EarlyReturnJsonTests(unittest.TestCase):
    """Empty trees and 0-match --where runs emit the same machine shape as
    full runs: --stats used to print bare text (or nothing under --quiet)
    and --replayGain left --json stdout unparseable or empty."""

    def _out(self, argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(argv)
        return rc, buf.getvalue()

    def test_stats_empty_tree_json_is_valid(self):
        with tempfile.TemporaryDirectory() as td:
            rc, out = self._out(["--stats", td, "--json"])
            self.assertEqual(rc, 0)
            doc = json.loads(out)
            self.assertEqual(doc["mode"], "stats")
            self.assertEqual(doc["payload"]["total_files"], 0)

    def test_stats_quiet_json_reaches_stdout(self):
        rc, out = self._out(
            [
                "--stats",
                str(Path(__file__).parent / "fixtures" / "library"),
                "--json",
                "--quiet",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["mode"], "stats")

    def test_replaygain_empty_tree_json_summary(self):
        with tempfile.TemporaryDirectory() as td:
            rc, out = self._out(["--replayGain", td, "--json"])
            self.assertEqual(rc, 0)
            doc = json.loads(out)
            self.assertEqual(doc["mode"], "replaygain")
            self.assertTrue(doc["dry_run"])
            self.assertEqual(doc["counts"]["albums_scanned"], 0)

    def test_replaygain_zero_where_json_summary(self):
        rc, out = self._out(
            [
                "--replayGain",
                str(Path(__file__).parent / "fixtures" / "library"),
                "--where",
                "rating > 99",
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        doc = json.loads(out)
        self.assertEqual(doc["mode"], "replaygain")
        self.assertEqual(doc["counts"]["albums"], 0)


class UnsupportedFlagRefusalTests(unittest.TestCase):
    """The applicability net (issue #48, Option A): a mode-specific flag on a
    mode that does not accept it refuses with exit 2 instead of silently
    doing nothing."""

    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_rule_on_stats_refuses(self):
        rc, out, err = self._run(["--stats", "--rule", "rating >= 4", "--json"])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--rule", err)

    def test_output_on_clean_refuses(self):
        with tempfile.TemporaryDirectory() as td:
            rc, _out, err = self._run(["--clean", td, "--output", "x.txt"])
        self.assertEqual(rc, 2)
        self.assertIn("--output", err)

    def test_accepted_flags_still_pass(self):
        rc, _out, err = self._run(
            [
                "--stats",
                str(Path(__file__).parent / "fixtures" / "library"),
                "--json",
                "--where",
                "rating >= 0",
                "--layout",
                "{artist}/{album}",
            ]
        )
        self.assertEqual(rc, 0)
        # stderr carries the progress bar, never an error line
        self.assertNotIn("error:", err)


class FailClosedConfigTests(unittest.TestCase):
    """The rating write passes refuse when the config file exists but cannot
    be parsed: a stray comma must not silently erase rating_protected_roots
    (issue #48, Option A)."""

    def _patch_config(self, td, body):
        return (
            mock.patch("lattice.config.CONFIG_FILE", str(Path(td) / "config.json")),
            body,
        )

    def test_apply_refuses_on_unparseable_config(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            cfg.write_text('{"rating_protected_roots": ["/x",}', encoding="utf-8")
            with mock.patch("lattice.config.CONFIG_FILE", str(cfg)):
                from lattice.modes.stripratings import run_stripratings

                rc = run_stripratings(td, dry_run=False, quiet=True)
            self.assertEqual(rc, 2)

    def test_dry_run_warns_but_runs(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            cfg.write_text("{,}", encoding="utf-8")
            with mock.patch("lattice.config.CONFIG_FILE", str(cfg)):
                from lattice.modes.stripratings import run_stripratings

                rc = run_stripratings(td, dry_run=True, quiet=True)
            self.assertEqual(rc, 0)


class FirstRunPromptTests(unittest.TestCase):
    """The first-run prompt must not persist a typo: a non-directory is
    re-asked, and only a real directory reaches config.json (the saved
    typo used to make every later run silently scan nothing)."""

    def test_non_directory_is_reasked_and_never_saved(self):
        with tempfile.TemporaryDirectory() as td:
            good = Path(td) / "Music"
            good.mkdir()
            out = io.StringIO()
            with (
                contextlib.redirect_stdout(out),
                mock.patch.object(sys.stdin, "isatty", return_value=True),
                mock.patch("lattice.config.get_library_roots", return_value=[]),
                mock.patch(
                    "builtins.input",
                    side_effect=["/tmp/lattice-no-such-typo", str(good)],
                ),
                mock.patch("lattice.config.CONFIG_FILE", str(Path(td) / "config.json")),
            ):
                rc = cli.main(["--stats"])
            self.assertEqual(rc, 0)
            saved = json.loads((Path(td) / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["library_root"], str(good))
            self.assertIn("is not a directory", out.getvalue())


class StdoutByDefaultTests(unittest.TestCase):
    """The v6.5.0 report discipline (issue 6): a report mode run without
    --output prints to the terminal and writes no file at all, anywhere --
    not the old cwd-relative default, and not a stray progress state. The
    help's own sentence ("omit it to print to the terminal") is the rule
    every report mode now honors; --output PATH remains the only way a
    report becomes a file."""

    FIXTURES = Path(__file__).parent / "fixtures" / "library"
    FLAC_SRC = FIXTURES / "Aphex Twin" / "Selected Ambient Works" / "01 - Xtal.flac"
    MP3_SRC = FIXTURES / "Cursive" / "Domestica" / "01 - The Casualty.mp3"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "Music"
        album = self.root / "Art" / "Album"
        album.mkdir(parents=True)
        shutil.copy(self.FLAC_SRC, album / "01.flac")
        shutil.copy(self.MP3_SRC, album / "02.mp3")
        self.scratch = Path(self._tmp.name) / "cwd"
        self.scratch.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _run_in_scratch(self, argv):
        old = os.getcwd()
        os.chdir(self.scratch)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(argv)
            return rc, buf.getvalue()
        finally:
            os.chdir(old)

    def _assert_no_litter(self):
        left = sorted(p.name for p in self.scratch.iterdir())
        self.assertEqual(left, [], f"stdout run littered cwd: {left}")

    def test_health_prints_and_litters_nothing(self):
        rc, out = self._run_in_scratch(["--health", str(self.root)])
        self.assertEqual(rc, 0)
        self.assertIn("LIBRARY HEALTH DIGEST", out)
        self._assert_no_litter()

    def test_library_tree_prints_and_litters_nothing(self):
        rc, out = self._run_in_scratch(["--library", str(self.root)])
        self.assertEqual(rc, 0)
        self.assertIn("Aphex Twin", out)
        self.assertIn("Xtal", out)
        self._assert_no_litter()

    def test_tag_audit_prints_and_litters_nothing(self):
        rc, out = self._run_in_scratch(["--auditTags", str(self.root)])
        self.assertEqual(rc, 0)
        self.assertIn("TAG AUDIT", out)
        self._assert_no_litter()

    def test_snapshot_prints_the_tsv_and_litters_nothing(self):
        rc, out = self._run_in_scratch(["--snapshot", str(self.root)])
        self.assertEqual(rc, 0)
        self.assertIn("# lattice snapshot v1", out)
        self.assertIn("01.flac", out)
        self._assert_no_litter()

    def test_diff_prints_and_litters_nothing(self):
        snap = Path(self._tmp.name) / "snap.tsv"
        rc, _ = self._run_in_scratch(
            ["--snapshot", "--output", str(snap), str(self.root)]
        )
        self.assertEqual(rc, 0)
        rc, out = self._run_in_scratch(["--diff", str(snap), str(self.root)])
        self.assertEqual(rc, 0)
        self.assertIn("SNAPSHOT DIFF REPORT", out)
        self._assert_no_litter()

    def test_mp3_scan_prints_and_keeps_no_progress_state(self):
        # The decoder is stubbed (the suite never invokes ffmpeg; a CI box
        # without it must reach the same code path).
        def run():
            with (
                mock.patch.object(
                    integrity_mod, "_find_ffmpeg", return_value="/fake/ffmpeg"
                ),
                mock.patch.object(
                    integrity_mod, "_ffmpeg_decode_check", return_value=(0, "")
                ),
            ):
                return cli.main(["--testMP3", str(self.root)])

        old = os.getcwd()
        os.chdir(self.scratch)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = run()
            out = buf.getvalue()
        finally:
            os.chdir(old)
        self.assertEqual(rc, 0)
        self.assertIn("MP3 INTEGRITY REPORT", out)
        self._assert_no_litter()

    def test_resume_without_an_output_file_refuses(self):
        # The decoder stub comes first on purpose: the missing-decoder
        # refusal (exit 2) fires before the resume check, and a CI box
        # without ffmpeg must still pin the resume rule, not just that one.
        def run():
            with (
                mock.patch.object(
                    integrity_mod, "_find_ffmpeg", return_value="/fake/ffmpeg"
                ),
                mock.patch.object(
                    integrity_mod, "_ffmpeg_decode_check", return_value=(0, "")
                ),
            ):
                return cli.main(["--testMP3", "--resume", str(self.root)])

        out, err = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = run()
        self.assertEqual(rc, 2)
        self.assertIn("--resume state lives beside the report file", err.getvalue())

    def test_output_still_writes_the_file(self):
        target = Path(self._tmp.name) / "digest.txt"
        rc, _ = self._run_in_scratch(
            ["--health", "--output", str(target), str(self.root)]
        )
        self.assertEqual(rc, 0)
        self.assertTrue(target.exists())
        self.assertIn("LIBRARY HEALTH DIGEST", target.read_text(encoding="utf-8"))

    def test_tui_defaults_are_the_config_names(self):
        # The lattice_-prefixed interactive names retired with the hazard
        # they guarded against (a CLI default file to clobber); the TUI's
        # prompt prefills are config.py's own constants now.
        self.assertEqual(tui.DEFAULT_HEALTH_OUTPUT, DEFAULT_HEALTH_OUTPUT)
        self.assertEqual(tui.DEFAULT_HEALTH_OUTPUT, "health_digest.txt")
        for name in dir(tui):
            if name.startswith("DEFAULT_"):
                self.assertFalse(
                    tui.__dict__[name].startswith("lattice_"),
                    f"{name} still carries the retired prefix",
                )


class WriteSummaryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "Album"
        self.root.mkdir()
        shutil.copy(MP3_SRC, self.root / "01.mp3")

    def tearDown(self):
        self._tmp.cleanup()

    def test_retag_json_summary(self):
        rc, out = _main(["--retag", str(self.root), "Screamo", "--apply", "--json"])
        self.assertEqual(rc, 0)
        doc = json.loads(out[out.index("{") :])
        self.assertEqual(doc["mode"], "retag")
        self.assertFalse(doc["dry_run"])
        self.assertEqual(doc["counts"]["updated"], 1)

    def test_clean_json_summary_dry_run_flag(self):
        rc, out = _main(["--clean", str(self.root), "--json"])
        self.assertEqual(rc, 0)
        doc = json.loads(out[out.index("{") :])
        self.assertEqual(doc["mode"], "clean")
        self.assertTrue(doc["dry_run"])
        self.assertIn("groups", doc["counts"])

    def test_apestrip_json_summary(self):
        rc, out = _main(["--apestrip", str(self.root), "--json"])
        self.assertEqual(rc, 0)
        doc = json.loads(out[out.index("{") :])
        self.assertEqual(doc["mode"], "apestrip")
        self.assertTrue(doc["dry_run"])
        self.assertEqual(doc["counts"]["files_with_ape"], 0)


class JsonStdoutPurityTests(unittest.TestCase):
    """--json with default stdout output (or --output -) is one parseable
    document; the intro banners used to prefix stdout in seven modes and
    broke json.loads for every pipeline consumer."""

    MODES = (
        "health",
        "healthScore",
        "auditTags",
        "auditAlbums",
        "auditBitrate",
        "auditReplayGain",
        "duplicates",
    )

    def _stdout(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv)
        return rc, out.getvalue()

    def test_each_audit_mode_stdout_is_pure_json(self):
        for mode in self.MODES:
            with self.subTest(mode=mode):
                rc, out = self._stdout(["--" + mode, str(FIXTURES), "--json"])
                self.assertEqual(rc, 0)
                doc = json.loads(out)  # raises on banner pollution
                self.assertIn("findings", doc)

    def test_explicit_stdout_selector_is_pure_json_too(self):
        rc, out = self._stdout(
            ["--duplicates", str(FIXTURES), "--json", "--output", "-"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["mode"], "duplicates")

    def test_no_findings_case_is_pure_json(self):
        with tempfile.TemporaryDirectory() as td:
            empty = Path(td) / "empty"
            empty.mkdir()
            rc, out = self._stdout(["--auditTags", str(empty), "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["findings"], 0)


if __name__ == "__main__":
    unittest.main()
