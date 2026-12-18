"""Tests for `--rerate`, the POPM rating reconciler (the 6.7.0 fold of
scripts/rerate.py, now a launcher). The brain is modes/stripratings.py's
rerate section: the fixed, measured REMAP (127 -> 64, 254 -> 196), MP3/POPM
only, idempotent, exercised against a copy of the committed fixture MP3."""

import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mutagen.id3 import ID3, ID3NoHeaderError, POPM

from lattice.modes.stripratings import remap_popm, rerate_file, run_rerate

MP3_SRC = (
    Path(__file__).parent
    / "fixtures"
    / "library"
    / "Cursive"
    / "Domestica"
    / "01 - The Casualty.mp3"
)


class RemapPopmTests(unittest.TestCase):
    def test_deadbeef_bytes_remap(self):
        self.assertEqual(remap_popm(127), 64)
        self.assertEqual(remap_popm(254), 196)

    def test_canonical_and_other_bytes_untouched(self):
        for b in (0, 64, 128, 196, 255, 100, 186, 242):
            self.assertIsNone(remap_popm(b))


class RerateFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._tmp.name, "track.mp3")
        shutil.copy(MP3_SRC, self.path)

    def tearDown(self):
        self._tmp.cleanup()

    def _set_popm(self, email, rating):
        try:
            tags = ID3(self.path)
        except ID3NoHeaderError:
            tags = ID3()
        tags.add(POPM(email=email, rating=rating, count=0))
        tags.save(self.path, v2_version=3)

    def _popm(self):
        return {
            getattr(p, "email", ""): p.rating for p in ID3(self.path).getall("POPM")
        }

    def test_remaps_deadbeef_2star(self):
        self._set_popm("Windows Media Player 9 Series", 127)
        changes, error = rerate_file(self.path, apply=True)
        self.assertIsNone(error)
        self.assertEqual(changes, [("Windows Media Player 9 Series", 127, 64)])
        self.assertEqual(self._popm()["Windows Media Player 9 Series"], 64)

    def test_remaps_deadbeef_4star(self):
        self._set_popm("Windows Media Player 9 Series", 254)
        rerate_file(self.path, apply=True)
        self.assertEqual(self._popm()["Windows Media Player 9 Series"], 196)

    def test_canonical_byte_left_alone(self):
        self._set_popm("Windows Media Player 9 Series", 196)
        self.assertEqual(rerate_file(self.path, apply=True), ([], None))
        self.assertEqual(self._popm()["Windows Media Player 9 Series"], 196)

    def test_idempotent(self):
        self._set_popm("Windows Media Player 9 Series", 254)
        rerate_file(self.path, apply=True)
        self.assertEqual(rerate_file(self.path, apply=True), ([], None))
        self.assertEqual(self._popm()["Windows Media Player 9 Series"], 196)

    def test_readonly_file_reports_error_and_leaves_byte(self):
        # M10: a failed save must come back as a per-file error result, not an
        # exception out of a function documented "never raises".
        self._set_popm("Windows Media Player 9 Series", 127)
        os.chmod(self.path, 0o444)
        try:
            changes, error = rerate_file(self.path, apply=True)
        finally:
            os.chmod(self.path, 0o644)
        self.assertEqual(changes, [])
        self.assertIn("save failed", error)
        self.assertEqual(self._popm()["Windows Media Player 9 Series"], 127)

    def test_only_remappable_frame_touched(self):
        # A MusicBee 4-star (186, already reads right) alongside a DeaDBeeF 254.
        self._set_popm("Windows Media Player 9 Series", 254)
        self._set_popm("MusicBee", 186)
        rerate_file(self.path, apply=True)
        popm = self._popm()
        self.assertEqual(popm["Windows Media Player 9 Series"], 196)
        self.assertEqual(popm["MusicBee"], 186)

    def test_read_pass_is_non_mutating(self):
        self._set_popm("DeaDBeeF", 127)
        changes, error = rerate_file(self.path)
        self.assertIsNone(error)
        self.assertEqual([(c[1], c[2]) for c in changes], [(127, 64)])
        self.assertEqual(self._popm()["DeaDBeeF"], 127)

    def test_missing_id3_is_not_an_error(self):
        empty = os.path.join(self._tmp.name, "bare.mp3")
        Path(empty).write_bytes(b"\xff\xfb\x90\x00" * 64)
        changes, error = rerate_file(empty)
        self.assertEqual(changes, [])
        self.assertIsNone(error)


class RunRerateTests(unittest.TestCase):
    """M10: one bad file must not kill the run; the error is counted, the
    exit code is nonzero, and the dry run reports the same read failures the
    apply run does."""

    def setUp(self):
        # Force non-TTY stdin: the write pass's confirm gate would block
        # `python -m unittest discover` on an interactive terminal.
        not_tty = mock.patch.object(sys.stdin, "isatty", return_value=False)
        not_tty.start()
        self.addCleanup(not_tty.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self):
        for dirpath, _dirs, files in os.walk(self.root):
            for f in files:
                os.chmod(os.path.join(dirpath, f), 0o644)
        self._tmp.cleanup()

    def _mp3(self, name, rating):
        p = os.path.join(self.root, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        shutil.copy(MP3_SRC, p)
        tags = ID3(p)
        tags.add(POPM(email="Windows Media Player 9 Series", rating=rating, count=0))
        tags.save(p, v2_version=3)
        return p

    def test_error_is_counted_and_run_completes(self):
        good = self._mp3("a.mp3", 127)
        bad = self._mp3("b.mp3", 127)
        os.chmod(bad, 0o444)
        rc = run_rerate(self.root, dry_run=False, quiet=True)
        self.assertEqual(rc, 1)
        self.assertEqual(ID3(good).getall("POPM")[0].rating, 64)  # still rerated
        log_text = Path(self.root, "rerate.log").read_text(encoding="utf-8")
        self.assertIn("[!]", log_text)
        self.assertIn("error(s).", log_text)

    def test_clean_run_exits_zero(self):
        self._mp3("a.mp3", 254)
        self.assertEqual(run_rerate(self.root, dry_run=False, quiet=True), 0)

    def test_already_compatible_mp3_needs_no_confirmation(self):
        self._mp3("a.mp3", 64)
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=True),
            mock.patch("lattice.modes.stripratings.confirm") as confirm,
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(run_rerate(self.root, dry_run=False, quiet=True), 0)
        confirm.assert_not_called()
        self.assertEqual(out.getvalue(), "")

    def test_hidden_dirs_are_pruned(self):
        # RR3: .testing/ album copies (and any dot-dir) must not be touched.
        hidden = self._mp3(".testing/a.mp3", 127)
        self._mp3("Album/b.mp3", 127)
        rc = run_rerate(self.root, dry_run=False, quiet=True)
        self.assertEqual(rc, 0)
        self.assertEqual(ID3(hidden).getall("POPM")[0].rating, 127)  # untouched

    def test_unopenable_log_is_a_clean_error(self):
        self._mp3("a.mp3", 127)
        bad = os.path.join(self.root, "no-such-dir", "rerate.log")
        rc = run_rerate(self.root, dry_run=False, log_path=bad, quiet=True)
        self.assertEqual(rc, 1)

    def test_dry_run_counts_the_same_read_errors_as_apply(self):
        # The read half of rerate_file must not swallow a read failure as
        # "no changes", or a dry run would claim 0 errors on files the apply
        # run then reports.
        bad = self._mp3("broken.mp3", 127)
        Path(bad).write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x7f" + b"\xff" * 64)

        _dry_changes, dry_error = rerate_file(bad)
        _apply_changes, apply_error = rerate_file(bad, apply=True)
        self.assertIsNotNone(dry_error)
        self.assertIsNotNone(apply_error)

        rc = run_rerate(self.root, dry_run=True, quiet=True)
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
