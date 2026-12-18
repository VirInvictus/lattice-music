import contextlib
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import lattice.modes.integrity as integrity_mod
from lattice.modes.integrity import (
    TIER_CORRUPT,
    TIER_METADATA,
    TIER_OK,
    TIER_SUSPECT,
    _find_files_by_ext_path,
    _progress_file,
    classify_decode,
    run_flac_mode,
    run_mp3_mode,
)

# Real stderr signatures captured from ffmpeg / libFLAC during the audit.
_CLAVISH = (
    "Error submitting packet to decoder: Invalid data found when processing input\n"
    "[mp3float] Header missing\n"
    "Error submitting packet to decoder: Invalid data found when processing input"
)
_BOM_NOISE = (
    "Incorrect BOM value: 0x3500\n"
    "Error reading frame artists, skipped\n"
    "Incorrect BOM value: 0x3500\n"
    "Error reading frame PERFORMER_SORT_ORDER, skipped"
)
_FLAC_TRAILING = (
    "*** Got error code 0:FLAC__STREAM_DECODER_ERROR_STATUS_LOST_SYNC "
    "after processing 2527850 samples"
)
_FLAC_TRUNCATED = (
    "*** Got error code 0:FLAC__STREAM_DECODER_ERROR_STATUS_LOST_SYNC "
    "after processing 1589248 samples"
)
_FLAC_TOTAL = 2527850


def _tier(*args, **kwargs):
    return classify_decode(*args, **kwargs)[0]


FIXTURES = Path(__file__).parent / "fixtures" / "library"
FLAC_SRC = FIXTURES / "Aphex Twin" / "Selected Ambient Works" / "01 - Xtal.flac"


class ClassifyDecodeTests(unittest.TestCase):
    def test_clean_is_ok(self):
        self.assertEqual(_tier(0, ""), TIER_OK)

    def test_pure_tag_noise_is_metadata(self):
        self.assertEqual(_tier(0, _BOM_NOISE), TIER_METADATA)

    def test_lone_header_missing_is_metadata(self):
        self.assertEqual(_tier(0, "[mp3float] Header missing"), TIER_METADATA)

    def test_lone_backstep_is_metadata(self):
        self.assertEqual(_tier(0, "[mp3float] invalid new backstep -1"), TIER_METADATA)

    def test_completed_decode_with_faults_is_suspect(self):
        # rc == 0: decoded to the end despite 'Invalid data' lines (it plays).
        self.assertEqual(_tier(0, _CLAVISH), TIER_SUSPECT)

    def test_single_decode_fault_is_suspect(self):
        self.assertEqual(
            _tier(0, "Error submitting packet to decoder: Invalid data found"),
            TIER_SUSPECT,
        )

    def test_unknown_line_is_suspect_not_hidden(self):
        self.assertEqual(_tier(0, "some unrecognized decoder whining"), TIER_SUSPECT)

    def test_mixed_metadata_and_decode_is_suspect(self):
        self.assertEqual(
            _tier(
                0, "Incorrect BOM value: 0x10\nError submitting packet: Invalid data"
            ),
            TIER_SUSPECT,
        )

    def test_cannot_open_is_corrupt(self):
        self.assertEqual(
            _tier(1, "Error opening input: Invalid data found when processing input"),
            TIER_CORRUPT,
        )

    def test_nonzero_exit_no_stderr_is_corrupt(self):
        self.assertEqual(_tier(1, ""), TIER_CORRUPT)

    def test_flac_trailing_is_suspect(self):
        self.assertEqual(_tier(1, _FLAC_TRAILING, _FLAC_TOTAL), TIER_SUSPECT)

    def test_flac_truncated_is_corrupt(self):
        self.assertEqual(_tier(1, _FLAC_TRUNCATED, _FLAC_TOTAL), TIER_CORRUPT)

    def test_flac_lostsync_without_declared_count_is_corrupt(self):
        # STREAMINFO unreadable: truncation cannot be ruled out, and a
        # decoder that failed (rc != 0) is corrupt, not "audio intact"
        # (the old SUSPECT reading exited 0 on genuinely broken files).
        self.assertEqual(_tier(1, _FLAC_TRAILING), TIER_CORRUPT)

    def test_lostsync_zero_samples_undeclared_is_corrupt(self):
        # A headerless LOST_SYNC (STREAMINFO unreadable) with a failed decode
        # used to read "audio intact, exit 0"; truncation cannot be ruled out
        # without the declared total, so a failed decode is corrupt.
        tier, _reason = classify_decode(1, "LOST_SYNC after processing 0 samples", None)
        self.assertEqual(tier, TIER_CORRUPT)

    def test_declared_trailing_data_stays_suspect(self):
        self.assertEqual(
            _tier(1, "LOST_SYNC after processing 44100 samples", 44100),
            TIER_SUSPECT,
        )

    def test_reason_is_returned(self):
        tier, reason = classify_decode(1, _FLAC_TRUNCATED, _FLAC_TOTAL)
        self.assertEqual(tier, TIER_CORRUPT)
        self.assertIn("1589248", reason)


class CommandBuilderTests(unittest.TestCase):
    """The scanners are exercised with mocked verdicts elsewhere, so the
    argv each subprocess engine receives is pinned here (AGENTS.md's
    command-builder seam). Nothing invokes flac or ffmpeg for real."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.td = Path(self._tmp.name)
        self.flac = self.td / "01.flac"
        shutil.copy(FLAC_SRC, self.flac)

    def tearDown(self):
        self._tmp.cleanup()

    def test_flac_verdict_invokes_libflac_test_mode(self):
        with mock.patch.object(
            integrity_mod, "run_proc", return_value=(0, "", "")
        ) as rp:
            tool, tier, _reason = integrity_mod._flac_verdict(
                str(self.flac), use_flac=True, ffmpeg_path=None
            )
        self.assertEqual(rp.call_args.args[0], ["flac", "-t", "-s", str(self.flac)])
        self.assertEqual(tool, "flac")
        self.assertEqual(tier, TIER_OK)

    def test_flac_verdict_falls_back_to_ffmpeg_without_flac(self):
        with mock.patch.object(
            integrity_mod, "_ffmpeg_decode_check", return_value=(0, "")
        ) as check:
            tool, tier, _reason = integrity_mod._flac_verdict(
                str(self.flac), use_flac=False, ffmpeg_path="/opt/ffmpeg"
            )
        check.assert_called_once_with("/opt/ffmpeg", self.flac)
        self.assertEqual(tool, "ffmpeg")
        self.assertEqual(tier, TIER_OK)

    def test_ffmpeg_decode_check_builds_demuxer_forced_argv(self):
        # The .part-style temp names and misprobed containers are exactly
        # what the forced demuxer exists to defeat; the argv is the contract.
        with mock.patch.object(integrity_mod.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stderr="  \n")
            rc, stderr = integrity_mod._ffmpeg_decode_check(
                "/usr/bin/ffmpeg", self.flac
            )
        self.assertEqual(
            run.call_args.args[0],
            [
                "/usr/bin/ffmpeg",
                "-v",
                "error",
                "-nostats",
                "-hide_banner",
                "-f",
                "flac",
                "-i",
                str(self.flac),
                "-vn",
                "-f",
                "null",
                "-",
            ],
        )
        self.assertEqual((rc, stderr), (0, ""))

    def test_ffmpeg_decode_check_skips_demuxer_for_unknown_suffix(self):
        # The trailing "-f null -" output sink is unconditional; only the
        # input-side demuxer is extension-driven, and an unmapped suffix
        # must not inject one.
        probe = self.td / "x.unusual"
        probe.write_bytes(b"not audio")
        with mock.patch.object(integrity_mod.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stderr="")
            integrity_mod._ffmpeg_decode_check("ffmpeg", probe)
        self.assertEqual(
            run.call_args.args[0],
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostats",
                "-hide_banner",
                "-i",
                str(probe),
                "-vn",
                "-f",
                "null",
                "-",
            ],
        )

    def test_ffmpeg_decode_check_reports_invocation_failure(self):
        with mock.patch.object(
            integrity_mod.subprocess, "run", side_effect=OSError("no exec")
        ):
            rc, stderr = integrity_mod._ffmpeg_decode_check("ffmpeg", self.flac)
        self.assertEqual(rc, -1)
        self.assertIn("FFmpeg invocation failed", stderr)

    def test_progress_save_creates_a_missing_parent(self):
        # The report's parent may not exist until the scan finishes; the
        # flushes and interrupt saves used to die on OSError and silently
        # drop every completed verdict.
        with tempfile.TemporaryDirectory() as td:
            pfile = Path(td) / "new" / "deep" / "out.progress.json"
            integrity_mod._save_progress(
                pfile, {"kind": "flac", "roots": []}, {"x": {"tier": TIER_OK}}
            )
            self.assertTrue(pfile.exists())

    def test_resume_refuses_on_an_empty_flac_tree(self):
        # The refusal runs before the empty-tree early return (an empty tree
        # used to exit 0 and skip the contract).
        with tempfile.TemporaryDirectory() as td:
            rc = integrity_mod.run_flac_mode(td, "-", 2, "flac", resume=True)
            self.assertEqual(rc, 2)

    def test_resume_refuses_on_an_empty_mp3_tree(self):
        with tempfile.TemporaryDirectory() as td:
            rc = integrity_mod.run_mp3_mode(
                td,
                "-",
                2,
                None,
                only_errors=True,
                verbose=False,
                quiet=True,
                resume=True,
            )
            self.assertEqual(rc, 2)

    def test_missing_decoder_refusal_is_never_quiet(self):
        # A real file so the refusal (not the empty-tree return) fires; the
        # tool lookups are patched because a refusal is printed even when
        # the caller asked for --quiet.
        work = Path(tempfile.mkdtemp())
        flac = work / "01.flac"
        shutil.copy(FLAC_SRC, flac)
        try:
            buf = io.StringIO()
            with (
                contextlib.redirect_stderr(buf),
                mock.patch.object(integrity_mod, "has_tool", return_value=False),
                mock.patch.object(integrity_mod, "_find_ffmpeg", return_value=None),
            ):
                rc = integrity_mod.run_flac_mode(str(work), "-", 2, "flac")
            self.assertEqual(rc, 2)
            self.assertIn("Neither 'flac' nor 'ffmpeg'", buf.getvalue())
        finally:
            shutil.rmtree(work)


class Mp3HeaderInfoTests(unittest.TestCase):
    def test_vbr_mode_is_the_member_name(self):
        # __class__.__name__ rendered every bitrate mode as "BitrateMode";
        # the row must carry the actual member ("CBR"/"VBR"/"ABR").
        from pathlib import Path

        from lattice.modes.integrity import _mutagen_header_info

        fixture = (
            Path(__file__).parent
            / "fixtures"
            / "library"
            / "Cursive"
            / "Domestica"
            / "01 - The Casualty.mp3"
        )
        meta = _mutagen_header_info(fixture)
        self.assertEqual(meta.get("vbr_mode"), "CBR")


class FindFilesByExtTests(unittest.TestCase):
    """The integrity file walk must agree with utils.iter_audio_dirs, which
    every other mode uses: hidden directories are pruned, and the order is
    stable so two scans of one library produce comparable reports."""

    def _tree(self, td: str) -> None:
        for rel in (
            "Zed/Album/02.mp3",
            "Zed/Album/01.mp3",
            "Abe/Album/01.mp3",
            ".testing/Copy/01.mp3",
            "Abe/.stash/01.mp3",
        ):
            p = Path(td) / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"")

    def test_hidden_dirs_pruned(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td)
            found = _find_files_by_ext_path([td], ".mp3")
            rels = {str(p.relative_to(td)) for p in found}
            self.assertEqual(
                rels,
                {
                    os.path.join("Zed", "Album", "02.mp3"),
                    os.path.join("Zed", "Album", "01.mp3"),
                    os.path.join("Abe", "Album", "01.mp3"),
                },
            )

    def test_results_are_sorted(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td)
            found = [str(p) for p in _find_files_by_ext_path([td], ".mp3")]
            self.assertEqual(found, sorted(found))

    def test_explicit_file_root_still_accepted(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "track.mp3"
            f.write_bytes(b"")
            self.assertEqual(_find_files_by_ext_path([str(f)], ".mp3"), [f])


class DecodeReportOrderTests(unittest.TestCase):
    """Rows come back in as_completed order, so the report sections sort by
    path; without that, two runs over an unchanged library produced
    differently-ordered reports that could not be diffed."""

    def test_ok_section_is_path_sorted(self):
        names = ["Abe", "Mid", "Zed"]
        # Sleep longest for the alphabetically-first directory, so with a pool
        # the futures complete in exactly reverse-sorted order. Without the
        # sort in _section the report comes out Zed/Mid/Abe and this fails;
        # relying on scheduling luck would have made the guard meaningless.
        delay = {n: (len(names) - i) * 0.02 for i, n in enumerate(names)}
        real = integrity_mod._scan_one_file

        def slow(path, ffmpeg_path, *, enrich=False):
            time.sleep(delay.get(Path(path).parent.name, 0.0))
            row = real(path, ffmpeg_path, enrich=enrich)
            row["tier"] = TIER_OK
            row["reason"] = "decode check skipped (test forces OK)"
            return row

        with tempfile.TemporaryDirectory() as td:
            for name in names:
                p = Path(td) / name / "01.mp3"
                p.parent.mkdir(parents=True)
                p.write_bytes(b"")
            out = Path(td) / "report.txt"
            # A decoder is never invoked: _find_ffmpeg fakes one (the scan
            # refuses without it) and the wrapped _scan_one_file returns OK
            # rows directly, which --no-only-errors then lists.
            with (
                mock.patch.object(
                    integrity_mod, "_find_ffmpeg", return_value="/fake/ffmpeg"
                ),
                mock.patch.object(integrity_mod, "_scan_one_file", slow),
            ):
                rc = run_mp3_mode(
                    [td],
                    str(out),
                    len(names),
                    None,
                    only_errors=False,
                    verbose=False,
                    quiet=True,
                )
            self.assertEqual(rc, 0)
            listed = [
                ln.strip()
                for ln in out.read_text(encoding="utf-8").splitlines()
                if ln.startswith("  ") and ln.strip().endswith("01.mp3")
            ]
            self.assertEqual(listed, sorted(listed))
            self.assertEqual(len(listed), 3)


class ProgressPersistenceTests(unittest.TestCase):
    """--resume (FLAC/MP3 scoped): every scan writes verdicts through to
    <output>.progress.json as it goes, an interrupted run leaves the state
    behind, a resumed run reuses recorded verdicts and scans only the
    remainder, and a completed scan deletes the state."""

    def _tree(self, td: str, ext: str, names=("A", "B", "C")) -> list[Path]:
        files = []
        for name in names:
            p = Path(td) / name / f"01{ext}"
            p.parent.mkdir(parents=True)
            p.write_bytes(b"")
            files.append(p)
        return files

    def test_flac_interrupt_leaves_state_and_resume_finishes(self):
        with tempfile.TemporaryDirectory() as td:
            files = self._tree(td, ".flac")
            out = Path(td) / "flac_errors.txt"
            pfile = Path(str(out) + ".progress.json")
            calls: list[str] = []
            armed = [True]  # run one raises for B; the resumed run never does

            def verdict(path, *, use_flac, ffmpeg_path):
                calls.append(path)
                if armed[0] and Path(path).parent.name == "B":
                    raise KeyboardInterrupt
                return ("flac", TIER_OK, "clean")

            with (
                mock.patch.object(integrity_mod, "has_tool", return_value=True),
                mock.patch.object(integrity_mod, "_flac_verdict", verdict),
            ):
                rc1 = run_flac_mode([td], str(out), 1, "flac", quiet=True)
            self.assertEqual(rc1, 130)
            self.assertTrue(pfile.exists())
            # The pool may have started files beyond the recorded verdicts
            # before the interrupt landed; the state holds what was recorded.
            cached = set(json.loads(pfile.read_text(encoding="utf-8"))["results"])
            self.assertIn(str(files[0]), cached)  # A, first in the 1-worker queue

            armed[0] = False
            before = len(calls)
            with (
                mock.patch.object(integrity_mod, "has_tool", return_value=True),
                mock.patch.object(integrity_mod, "_flac_verdict", verdict),
            ):
                rc2 = run_flac_mode([td], str(out), 1, "flac", resume=True, quiet=True)
            self.assertEqual(rc2, 0)
            # The rerun scans exactly the files the interrupted run never recorded.
            self.assertEqual(set(calls[before:]), {str(p) for p in files} - cached)
            # The full report covers every file; completion cleared the state.
            self.assertIn("Scanned: 3", out.read_text(encoding="utf-8"))
            self.assertFalse(pfile.exists())

    def test_flac_resume_discards_state_when_the_tool_changes(self):
        # A libFLAC verdict is not comparable to one from ffmpeg's stricter
        # decoder; the state must be ignored rather than trusted.
        with tempfile.TemporaryDirectory() as td:
            files = self._tree(td, ".flac")
            out = Path(td) / "flac_errors.txt"
            pfile = Path(str(out) + ".progress.json")
            calls: list[str] = []
            armed = [True]

            def verdict(path, *, use_flac, ffmpeg_path):
                calls.append(path)
                if armed[0] and Path(path).parent.name == "B":
                    raise KeyboardInterrupt
                return ("flac", TIER_OK, "clean")

            with (
                mock.patch.object(integrity_mod, "has_tool", return_value=True),
                mock.patch.object(integrity_mod, "_flac_verdict", verdict),
            ):
                run_flac_mode([td], str(out), 1, "flac", quiet=True)
            self.assertTrue(pfile.exists())

            armed[0] = False
            before = len(calls)
            with (
                mock.patch.object(integrity_mod, "has_tool", return_value=True),
                # The tool-change flip needs an actual ffmpeg to resolve: on
                # a runner without one, use_flac would stay True and the
                # state would match, hiding the discard this test pins.
                mock.patch.object(
                    integrity_mod, "_find_ffmpeg", return_value="/fake/ffmpeg"
                ),
                mock.patch.object(integrity_mod, "_flac_verdict", verdict),
            ):
                # prefer=ffmpeg flips use_flac, invalidating every cached verdict.
                run_flac_mode([td], str(out), 1, "ffmpeg", resume=True, quiet=True)
            # Every file was re-scanned despite the state file existing.
            self.assertEqual(set(calls[before:]), {str(p) for p in files})

    def test_mp3_resume_reuses_verdicts_including_corrupt_rows(self):
        with tempfile.TemporaryDirectory() as td:
            files = self._tree(td, ".mp3")
            out = Path(td) / "mp3_results.txt"
            pfile = _progress_file(str(out))
            calls: list[str] = []
            armed = [True]
            real = integrity_mod._scan_one_file

            def scan(path, ffmpeg_path, *, enrich=False):
                calls.append(str(path))
                if armed[0] and Path(path).parent.name == "B":
                    raise KeyboardInterrupt
                row = real(path, ffmpeg_path, enrich=enrich)
                if Path(path).parent.name == "C":
                    row["tier"] = TIER_CORRUPT
                    row["reason"] = "decode failed (test fixture)"
                return row

            with (
                # A decoder must resolve for the scan to run at all (the
                # missing-decoder refusal fires first these days); the decode
                # itself is stubbed so the test never needs a real ffmpeg.
                mock.patch.object(
                    integrity_mod, "_find_ffmpeg", return_value="/fake/ffmpeg"
                ),
                mock.patch.object(
                    integrity_mod, "_ffmpeg_decode_check", return_value=(0, "")
                ),
                mock.patch.object(integrity_mod, "_scan_one_file", scan),
            ):
                rc1 = run_mp3_mode(
                    [td], str(out), 1, None, only_errors=True, verbose=False, quiet=True
                )
            self.assertEqual(rc1, 130)
            cached = set(json.loads(pfile.read_text(encoding="utf-8"))["results"])

            armed[0] = False
            before = len(calls)
            with (
                # Same decoder stub as run 1: the resume scan_id carries the
                # resolved ffmpeg path, so the two runs must resolve it the
                # same way or the recorded state is discarded as foreign.
                mock.patch.object(
                    integrity_mod, "_find_ffmpeg", return_value="/fake/ffmpeg"
                ),
                mock.patch.object(
                    integrity_mod, "_ffmpeg_decode_check", return_value=(0, "")
                ),
                mock.patch.object(integrity_mod, "_scan_one_file", scan),
            ):
                rc2 = run_mp3_mode(
                    [td],
                    str(out),
                    1,
                    None,
                    only_errors=True,
                    verbose=False,
                    quiet=True,
                    resume=True,
                )
            self.assertEqual(rc2, 1)  # C's cached CORRUPT keeps the exit code
            second_run = set(calls[before:])
            self.assertEqual(second_run, {str(p) for p in files} - cached)
            report = out.read_text(encoding="utf-8")
            self.assertIn("Scanned: 3", report)
            self.assertIn("decode failed (test fixture)", report)  # cached row
            self.assertFalse(pfile.exists())

    def test_flac_resume_interrupt_keeps_the_cached_verdicts(self):
        # The resumed run owns the whole state file: every flush and the
        # interrupt save rewrite it wholesale, so the reused verdicts must
        # ride inside `state`. They used to sit in a separate dict, and a
        # second interrupt (or the periodic flush) erased run 1's work.
        with tempfile.TemporaryDirectory() as td:
            files = self._tree(td, ".flac")
            out = Path(td) / "flac_errors.txt"
            pfile = Path(str(out) + ".progress.json")
            # run 1 raises for B; the resumed run 2 raises for C.
            armed = [True, True]

            def verdict(path, *, use_flac, ffmpeg_path):
                parent = Path(path).parent.name
                if parent == "B" and armed[0]:
                    raise KeyboardInterrupt
                if parent == "C" and armed[1]:
                    raise KeyboardInterrupt
                return ("flac", TIER_OK, "clean")

            with (
                mock.patch.object(integrity_mod, "has_tool", return_value=True),
                mock.patch.object(integrity_mod, "_flac_verdict", verdict),
            ):
                run_flac_mode([td], str(out), 1, "flac", quiet=True)
            self.assertTrue(pfile.exists())
            run1 = set(json.loads(pfile.read_text(encoding="utf-8"))["results"])

            armed[0] = False
            with (
                mock.patch.object(integrity_mod, "has_tool", return_value=True),
                mock.patch.object(integrity_mod, "_flac_verdict", verdict),
            ):
                rc2 = run_flac_mode([td], str(out), 1, "flac", resume=True, quiet=True)
            self.assertEqual(rc2, 130)
            self.assertTrue(pfile.exists())
            run2 = set(json.loads(pfile.read_text(encoding="utf-8"))["results"])
            # Run 1's verdict (A) survived the second interrupt, and the
            # state now also holds everything run 2 recorded before it (B).
            self.assertIn(str(files[0]), run2)
            self.assertIn(str(files[1]), run2)
            self.assertNotIn(str(files[2]), run2)
            self.assertLessEqual(run1, run2)

    def test_mp3_resume_interrupt_keeps_the_cached_verdicts(self):
        # Same wipe for the decode scan: the resumed run's flushes used to
        # overwrite the state with the new session's results alone.
        with tempfile.TemporaryDirectory() as td:
            files = self._tree(td, ".mp3")
            out = Path(td) / "mp3_results.txt"
            pfile = _progress_file(str(out))
            armed = [True, True]

            def scan(path, ffmpeg_path, *, enrich=False):
                parent = Path(path).parent.name
                if parent == "B" and armed[0]:
                    raise KeyboardInterrupt
                if parent == "C" and armed[1]:
                    raise KeyboardInterrupt
                return {"path": str(path), "tier": TIER_OK, "reason": "decode ok"}

            with (
                mock.patch.object(
                    integrity_mod, "_find_ffmpeg", return_value="/fake/ffmpeg"
                ),
                mock.patch.object(
                    integrity_mod, "_ffmpeg_decode_check", return_value=(0, "")
                ),
                mock.patch.object(integrity_mod, "_scan_one_file", scan),
            ):
                run_mp3_mode(
                    [td], str(out), 1, None, only_errors=True, verbose=False, quiet=True
                )
            self.assertTrue(pfile.exists())
            run1 = set(json.loads(pfile.read_text(encoding="utf-8"))["results"])

            armed[0] = False
            with (
                mock.patch.object(
                    integrity_mod, "_find_ffmpeg", return_value="/fake/ffmpeg"
                ),
                mock.patch.object(
                    integrity_mod, "_ffmpeg_decode_check", return_value=(0, "")
                ),
                mock.patch.object(integrity_mod, "_scan_one_file", scan),
            ):
                rc2 = run_mp3_mode(
                    [td],
                    str(out),
                    1,
                    None,
                    only_errors=True,
                    verbose=False,
                    quiet=True,
                    resume=True,
                )
            self.assertEqual(rc2, 130)
            self.assertTrue(pfile.exists())
            run2 = set(json.loads(pfile.read_text(encoding="utf-8"))["results"])
            self.assertIn(str(files[0]), run2)
            self.assertIn(str(files[1]), run2)
            self.assertNotIn(str(files[2]), run2)
            self.assertLessEqual(run1, run2)

    def test_progress_load_rejects_foreign_or_corrupt_state(self):
        with tempfile.TemporaryDirectory() as td:
            pfile = Path(td) / "r.txt.progress.json"
            scan_id = {"kind": "flac", "use_flac": True}
            self.assertIsNone(integrity_mod._load_progress(pfile, scan_id))
            pfile.write_text("not json", encoding="utf-8")
            self.assertIsNone(integrity_mod._load_progress(pfile, scan_id))
            integrity_mod._save_progress(pfile, scan_id, {"/x": {"tier": TIER_OK}})
            self.assertEqual(
                integrity_mod._load_progress(pfile, scan_id),
                {"/x": {"tier": TIER_OK}},
            )
            self.assertIsNone(
                integrity_mod._load_progress(pfile, {"kind": "flac", "use_flac": False})
            )


class ResumeStaleCacheTests(unittest.TestCase):
    """A resumed scan owns only the live tree: verdicts recorded for files
    deleted since the interrupted run must not ride the resume (they used to
    be tallied and flagged, forcing exit 1 on a clean tree), and a progress
    file from a different root must not be reused (scan_id carries roots)."""

    def test_flac_resume_drops_entries_for_deleted_files(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "01.flac"
            p.write_bytes(b"")
            out = Path(td) / "flac.txt"
            scan_id = {"kind": "flac", "use_flac": True, "roots": sorted([td])}
            integrity_mod._save_progress(
                _progress_file(str(out)),
                scan_id,
                {
                    str(p): {"tool": "flac", "tier": TIER_OK, "reason": "old"},
                    str(Path(td) / "deleted.flac"): {
                        "tool": "flac",
                        "tier": TIER_CORRUPT,
                        "reason": "gone",
                    },
                },
            )
            with (
                mock.patch.object(integrity_mod, "has_tool", return_value=True),
                mock.patch.object(integrity_mod, "_find_ffmpeg", return_value=None),
                mock.patch.object(
                    integrity_mod,
                    "_flac_verdict",
                    return_value=("flac", TIER_OK, "ok"),
                ),
            ):
                rc = run_flac_mode([td], str(out), 1, "flac", resume=True, quiet=True)
            self.assertEqual(rc, 0)
            report = out.read_text(encoding="utf-8")
            self.assertIn("OK: 1", report)
            self.assertNotIn("deleted.flac", report)

    def test_flac_resume_ignores_state_from_another_root(self):
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            live = Path(td2) / "01.flac"
            live.write_bytes(b"")
            out = Path(td2) / "flac.txt"
            old_id = {"kind": "flac", "use_flac": True, "roots": sorted([td1])}
            integrity_mod._save_progress(
                _progress_file(str(out)),
                old_id,
                {
                    str(Path(td1) / "01.flac"): {
                        "tool": "flac",
                        "tier": TIER_CORRUPT,
                        "reason": "other lib",
                    }
                },
            )
            calls: list[str] = []

            def verdict(path, use_flac=True, ffmpeg_path=None):
                calls.append(path)
                return ("flac", TIER_OK, "ok")

            with (
                mock.patch.object(integrity_mod, "has_tool", return_value=True),
                mock.patch.object(integrity_mod, "_find_ffmpeg", return_value=None),
                mock.patch.object(integrity_mod, "_flac_verdict", side_effect=verdict),
            ):
                rc = run_flac_mode([td2], str(out), 1, "flac", resume=True, quiet=True)
            self.assertEqual(rc, 0)
            # The live file was re-verified (foreign state not reused) and
            # the other library's corrupt verdict is gone from the report.
            self.assertEqual(
                [c for c in calls if c.endswith("01.flac") and td2 in c], [str(live)]
            )
            self.assertNotIn("CORRUPT", out.read_text(encoding="utf-8"))

    def test_mp3_resume_drops_entries_for_deleted_files(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "01.mp3"
            p.write_bytes(b"")
            out = Path(td) / "mp3.txt"
            scan_id = {"kind": ".mp3", "ffmpeg": "/fake/ffmpeg", "roots": sorted([td])}
            integrity_mod._save_progress(
                _progress_file(str(out)),
                scan_id,
                {
                    str(p): {"tier": TIER_OK, "path": str(p)},
                    str(Path(td) / "deleted.mp3"): {
                        "tier": TIER_CORRUPT,
                        "path": str(Path(td) / "deleted.mp3"),
                        "reason": "gone",
                    },
                },
            )
            with (
                mock.patch.object(
                    integrity_mod, "_find_ffmpeg", return_value="/fake/ffmpeg"
                ),
                mock.patch.object(
                    integrity_mod, "_ffmpeg_decode_check", return_value=(0, "")
                ),
                mock.patch.object(
                    integrity_mod,
                    "_scan_one_file",
                    side_effect=lambda path, ffmpeg_path, *, enrich=False: {
                        "path": path,
                        "tool": "ffmpeg",
                        "tier": TIER_OK,
                        "reason": "",
                    },
                ),
            ):
                rc = run_mp3_mode(
                    [td],
                    str(out),
                    1,
                    None,
                    only_errors=True,
                    verbose=False,
                    quiet=True,
                    resume=True,
                )
            self.assertEqual(rc, 0)
            self.assertNotIn("deleted.mp3", out.read_text(encoding="utf-8"))


class FlacToolHonestyTests(unittest.TestCase):
    """--prefer ffmpeg that cannot be honored warns instead of silently
    switching decoders, and an explicit --ffmpeg path is actually used (it
    never reached the FLAC mode before)."""

    def _tree(self, td: str, names=("A", "B")) -> list[Path]:
        files = []
        for name in names:
            p = Path(td) / name / "01.flac"
            p.parent.mkdir(parents=True)
            p.write_bytes(b"")
            files.append(p)
        return files

    def test_unhonorable_prefer_ffmpeg_warns_and_falls_back(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td)
            out = Path(td) / "flac_errors.txt"
            calls: list[bool] = []

            def verdict(path, *, use_flac, ffmpeg_path):
                calls.append(use_flac)
                return ("flac", TIER_OK, "clean")

            err = io.StringIO()
            with (
                mock.patch.object(
                    integrity_mod, "has_tool", side_effect=lambda t: t == "flac"
                ),
                mock.patch.object(integrity_mod, "_find_ffmpeg", return_value=None),
                mock.patch.object(integrity_mod, "_flac_verdict", verdict),
                contextlib.redirect_stderr(err),
            ):
                rc = run_flac_mode([td], str(out), 1, "ffmpeg", quiet=False)
            self.assertEqual(rc, 0)
            # The scan ran on libFLAC, and the stderr page says so.
            self.assertTrue(calls and all(calls))
            self.assertIn("falling back to flac", err.getvalue())

    def test_explicit_ffmpeg_path_is_honored(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td)
            fake_ffmpeg = Path(td) / "bin" / "ffmpeg"
            fake_ffmpeg.parent.mkdir()
            fake_ffmpeg.write_bytes(b"")
            out = Path(td) / "flac_errors.txt"
            calls: list[tuple[bool, str]] = []

            def verdict(path, *, use_flac, ffmpeg_path):
                calls.append((use_flac, ffmpeg_path))
                return ("ffmpeg", TIER_OK, "clean")

            with (
                mock.patch.object(integrity_mod, "has_tool", return_value=False),
                mock.patch.object(integrity_mod, "_flac_verdict", verdict),
            ):
                rc = run_flac_mode(
                    [td], str(out), 1, "ffmpeg", ffmpeg=str(fake_ffmpeg), quiet=True
                )
            self.assertEqual(rc, 0)
            self.assertTrue(calls)
            self.assertFalse(calls[0][0])  # ffmpeg, not flac
            self.assertEqual(calls[0][1], str(fake_ffmpeg))

    def test_resume_survives_a_damaged_cached_record(self):
        # The state file is best-effort by contract: a record truncated by
        # the interrupt (tier key gone) must degrade to OK, not KeyError the
        # run. A fresh-stats record (size/mtime match) is reused whatever
        # else is damaged.
        with tempfile.TemporaryDirectory() as td:
            files = self._tree(td, names=("A",))
            out = Path(td) / "flac_errors.txt"
            pfile = Path(str(out) + ".progress.json")
            scan_id = {"kind": "flac", "use_flac": True, "roots": sorted([td])}
            pfile.parent.mkdir(parents=True, exist_ok=True)
            st = files[0].stat()
            integrity_mod._save_progress(
                pfile,
                scan_id,
                {
                    str(files[0]): {
                        "tool": "flac",
                        "size": st.st_size,
                        "mtime_ns": st.st_mtime_ns,
                    }
                },
            )

            def verdict(path, *, use_flac, ffmpeg_path):
                raise AssertionError("a fresh record must not be rescanned")

            with (
                mock.patch.object(integrity_mod, "has_tool", return_value=True),
                mock.patch.object(integrity_mod, "_flac_verdict", verdict),
            ):
                rc = run_flac_mode([td], str(out), 1, "flac", resume=True, quiet=True)
            self.assertEqual(rc, 0)
            report = out.read_text(encoding="utf-8")
            self.assertIn("Scanned: 1", report)
            self.assertFalse(pfile.exists())

    def test_resume_reverifies_a_stale_record(self):
        # Format 2 freshness: a file repaired in place between the
        # interrupted scan and the resume moves its (size, mtime_ns), so the
        # old verdict is dropped and the file is re-decoded (the path-only
        # filter used to reuse the stale CORRUPT verdict forever).
        with tempfile.TemporaryDirectory() as td:
            files = self._tree(td, names=("A",))
            out = Path(td) / "flac_errors.txt"
            pfile = Path(str(out) + ".progress.json")
            scan_id = {"kind": "flac", "use_flac": True, "roots": sorted([td])}
            integrity_mod._save_progress(
                pfile,
                scan_id,
                {
                    str(files[0]): {
                        "tool": "flac",
                        "tier": "CORRUPT",
                        "reason": "old damage",
                        "size": 1,
                        "mtime_ns": 1,
                    }
                },
            )
            rescanned: list[str] = []

            def verdict(path, *, use_flac, ffmpeg_path):
                rescanned.append(path)
                return ("flac", "OK", "decode ok")

            with (
                mock.patch.object(integrity_mod, "has_tool", return_value=True),
                mock.patch.object(integrity_mod, "_flac_verdict", side_effect=verdict),
            ):
                rc = run_flac_mode([td], str(out), 1, "flac", resume=True, quiet=True)
            self.assertEqual(rc, 0)
            self.assertEqual(len(rescanned), 1)


class MissingDecoderRefusalTests(unittest.TestCase):
    """A decode scan with no decoder available must refuse (exit 2), not
    grade every file OK with 'decode check skipped' and exit 0: a scan that
    verified nothing reporting success is the worst possible report."""

    def _tree(self, td: str, ext: str) -> Path:
        p = Path(td) / "Album" / f"01{ext}"
        p.parent.mkdir(parents=True)
        p.write_bytes(b"")
        return p

    def test_mp3_without_ffmpeg_refuses(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td, ".mp3")
            out = Path(td) / "mp3_errors.txt"
            scanned: list[str] = []

            def scan(path, ffmpeg_path, *, enrich=False):
                scanned.append(str(path))
                return {"path": str(path), "tier": TIER_OK, "reason": ""}

            with (
                mock.patch.object(integrity_mod, "_find_ffmpeg", return_value=None),
                mock.patch.object(integrity_mod, "_scan_one_file", scan),
            ):
                rc = run_mp3_mode(
                    [td], str(out), 1, None, only_errors=True, verbose=False, quiet=True
                )
            self.assertEqual(rc, 2)
            self.assertEqual(scanned, [])
            self.assertFalse(out.exists())

    def test_opus_without_ffmpeg_still_refuses(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td, ".opus")
            out = Path(td) / "opus_errors.txt"
            with mock.patch.object(integrity_mod, "_find_ffmpeg", return_value=None):
                rc = integrity_mod.run_opus_mode(
                    [td],
                    str(out),
                    1,
                    None,
                    only_errors=True,
                    verbose=False,
                    quiet=True,
                )
            self.assertEqual(rc, 2)
            self.assertFalse(out.exists())


class WavWmaModeTests(unittest.TestCase):
    """The WAV and WMA decode scans had zero coverage (P3-5): they are
    thin _run_decode_scan wrappers, so the tiers are covered upstream;
    what needs pinning here is the refusal (no decoder = exit 2, never a
    successful-looking empty scan) and each wrapper's own plumbing (the
    ffmpeg format name, the report default, the title)."""

    def _tree(self, td: str, ext: str) -> Path:
        p = Path(td) / "Album" / f"01{ext}"
        p.parent.mkdir(parents=True)
        p.write_bytes(b"")
        return p

    def test_wav_without_ffmpeg_refuses(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td, ".wav")
            out = Path(td) / "wav_errors.txt"
            scanned: list[str] = []

            def scan(path, ffmpeg_path, *, enrich=False):
                scanned.append(str(path))
                return {"path": str(path), "tier": TIER_OK, "reason": ""}

            with (
                mock.patch.object(integrity_mod, "_find_ffmpeg", return_value=None),
                mock.patch.object(integrity_mod, "_scan_one_file", scan),
            ):
                rc = integrity_mod.run_wav_mode(
                    [td], str(out), 1, None, only_errors=True, verbose=False, quiet=True
                )
            self.assertEqual(rc, 2)
            self.assertEqual(scanned, [])
            self.assertFalse(out.exists())

    def test_wma_without_ffmpeg_refuses(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td, ".wma")
            out = Path(td) / "wma_errors.txt"
            with mock.patch.object(integrity_mod, "_find_ffmpeg", return_value=None):
                rc = integrity_mod.run_wma_mode(
                    [td], str(out), 1, None, only_errors=True, verbose=False, quiet=True
                )
            self.assertEqual(rc, 2)
            self.assertFalse(out.exists())

    def test_wav_scan_writes_report_and_flags_corrupt(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td, ".wav")
            out = Path(td) / "wav_errors.txt"

            def scan(path, ffmpeg_path, *, enrich=False):
                return {
                    "path": str(path),
                    "tier": TIER_CORRUPT,
                    "reason": "decoder exit code 1",
                }

            with (
                mock.patch.object(
                    integrity_mod, "_find_ffmpeg", return_value="/usr/bin/ffmpeg"
                ),
                mock.patch.object(integrity_mod, "_scan_one_file", scan),
            ):
                rc = integrity_mod.run_wav_mode(
                    [td], str(out), 1, None, only_errors=True, verbose=False, quiet=True
                )
            self.assertEqual(rc, 1)
            body = out.read_text()
            self.assertIn("WAV INTEGRITY REPORT", body)
            self.assertIn("01.wav", body)

    def test_wma_scan_writes_report_and_flags_corrupt(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td, ".wma")
            out = Path(td) / "wma_errors.txt"

            def scan(path, ffmpeg_path, *, enrich=False):
                return {
                    "path": str(path),
                    "tier": TIER_CORRUPT,
                    "reason": "decoder exit code 1",
                }

            with (
                mock.patch.object(
                    integrity_mod, "_find_ffmpeg", return_value="/usr/bin/ffmpeg"
                ),
                mock.patch.object(integrity_mod, "_scan_one_file", scan),
            ):
                rc = integrity_mod.run_wma_mode(
                    [td], str(out), 1, None, only_errors=True, verbose=False, quiet=True
                )
            self.assertEqual(rc, 1)
            body = out.read_text()
            self.assertIn("WMA INTEGRITY REPORT", body)
            self.assertIn("01.wma", body)

    def test_wav_scan_all_clean_is_exit_zero(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td, ".wav")
            out = Path(td) / "wav_errors.txt"

            def scan(path, ffmpeg_path, *, enrich=False):
                return {"path": str(path), "tier": TIER_OK, "reason": ""}

            with (
                mock.patch.object(
                    integrity_mod, "_find_ffmpeg", return_value="/usr/bin/ffmpeg"
                ),
                mock.patch.object(integrity_mod, "_scan_one_file", scan),
            ):
                rc = integrity_mod.run_wav_mode(
                    [td], str(out), 1, None, only_errors=True, verbose=False, quiet=True
                )
            # The report always writes (the summary is the record); the
            # exit code is what a gate keys on.
            self.assertEqual(rc, 0)
            self.assertIn("Corrupt: 0", out.read_text())


class StdoutReportTests(unittest.TestCase):
    """--output - pipes the report to stdout (the resolve_output contract).
    The decode scans used to Path().resolve() the dash into a literal file
    named '-' in the caller's cwd, so the whole report landed on disk while
    stdout got nothing."""

    def _tree(self, td: str, ext: str) -> Path:
        p = Path(td) / "Album" / f"01{ext}"
        p.parent.mkdir(parents=True)
        p.write_bytes(b"")
        return p

    def _run_in_cwd(self, run, td: str):
        """Run `run()` with the cwd pinned to a scratch dir, returning its
        return code and captured stdout (the old bug littered '-' into cwd)."""
        scratch = Path(td) / "cwd"
        scratch.mkdir()
        old = os.getcwd()
        os.chdir(scratch)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = run()
            return rc, buf.getvalue(), scratch
        finally:
            os.chdir(old)

    def test_mp3_output_dash_streams_to_stdout(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td, ".mp3")

            def run():
                with (
                    mock.patch.object(
                        integrity_mod, "_find_ffmpeg", return_value="/fake/ffmpeg"
                    ),
                    mock.patch.object(
                        integrity_mod, "_ffmpeg_decode_check", return_value=(0, "")
                    ),
                ):
                    return run_mp3_mode(
                        [td],
                        "-",
                        1,
                        None,
                        only_errors=True,
                        verbose=False,
                        quiet=True,
                    )

            rc, out, scratch = self._run_in_cwd(run, td)
            self.assertEqual(rc, 0)
            self.assertIn("MP3 INTEGRITY REPORT", out)
            self.assertIn("Scanned: 1", out)
            self.assertFalse((scratch / "-").exists(), "littered a '-' file in cwd")

    def test_opus_output_dash_streams_to_stdout(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td, ".opus")

            def run():
                with (
                    mock.patch.object(
                        integrity_mod, "_find_ffmpeg", return_value="/fake/ffmpeg"
                    ),
                    mock.patch.object(
                        integrity_mod, "_ffmpeg_decode_check", return_value=(0, "")
                    ),
                ):
                    return integrity_mod.run_opus_mode(
                        [td], "-", 1, None, only_errors=True, verbose=False, quiet=True
                    )

            rc, out, scratch = self._run_in_cwd(run, td)
            self.assertEqual(rc, 0)
            self.assertIn("OPUS INTEGRITY REPORT", out)
            self.assertFalse((scratch / "-").exists(), "littered a '-' file in cwd")

    def test_flac_output_dash_still_streams_to_stdout(self):
        # The FLAC mode was already correct; pinned so the fix stays honest
        # about which sibling had the gap.
        with tempfile.TemporaryDirectory() as td:
            self._tree(td, ".flac")

            def run():
                with (
                    mock.patch.object(integrity_mod, "has_tool", return_value=True),
                    mock.patch.object(
                        integrity_mod,
                        "_flac_verdict",
                        return_value=("flac", TIER_OK, "clean"),
                    ),
                ):
                    return run_flac_mode([td], "-", 1, "flac", quiet=True)

            rc, out, scratch = self._run_in_cwd(run, td)
            self.assertEqual(rc, 0)
            self.assertIn("FLAC INTEGRITY REPORT", out)
            self.assertFalse((scratch / "-").exists(), "littered a '-' file in cwd")


if __name__ == "__main__":
    unittest.main()
