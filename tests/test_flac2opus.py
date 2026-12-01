"""Tests for scripts/flac2opus.py, the FLAC->Opus converter (still a
standalone script; the package fold is issue #24). The brain is
convert_and_verify, exercised against a copy of the committed FLAC fixture
with the ffmpeg subprocess mocked (the suite never invokes ffmpeg) and the
Opus container stubbed where a save must be simulated. The v6.6.2 hardening
is the contract here: a pre-existing same-stem .opus is never touched, every
failure cleans only the .part temp file and keeps the original FLAC, and the
FLAC's own ReplayGain_* stamps are not copied onto the Opus output."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import flac2opus
from mutagen.flac import FLAC

FIXTURES = Path(__file__).parent / "fixtures" / "library"
FLAC_SRC = FIXTURES / "Aphex Twin" / "Selected Ambient Works" / "01 - Xtal.flac"


class _FakeOpus:
    """The slice of mutagen's OggOpus that convert_and_verify touches."""

    def __init__(self, length):
        self.info = type("Info", (), {"length": length})()
        self.saved = False
        self.copied = {}
        self._pictures = []

    def get(self, key, default):
        return self._pictures if key == "metadata_block_picture" else default

    def __setitem__(self, key, value):
        self.copied[key] = value

    def save(self):
        self.saved = True


class ConvertAndVerifyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.td = Path(self._tmp.name)
        self.flac = self.td / "01.flac"
        shutil.copy(FLAC_SRC, self.flac)
        self.flac_len = FLAC(str(self.flac)).info.length

    def tearDown(self):
        self._tmp.cleanup()

    def _deps(self, factory):
        return {"FLAC": FLAC, "OggOpus": factory}

    def test_pre_existing_same_stem_opus_is_never_touched(self):
        opus = self.td / "01.opus"
        opus.write_bytes(b"PRESERVE ME")
        ran: list = []
        with mock.patch.object(
            flac2opus.subprocess, "run", side_effect=lambda *a, **k: ran.append(a)
        ):
            ok = flac2opus.convert_and_verify(
                str(self.flac), 128, self._deps(lambda p: None), False
            )
        self.assertFalse(ok)
        self.assertEqual(opus.read_bytes(), b"PRESERVE ME")
        self.assertTrue(self.flac.exists())
        self.assertEqual(ran, [])

    def test_dry_run_runs_no_ffmpeg(self):
        ran: list = []
        with mock.patch.object(
            flac2opus.subprocess, "run", side_effect=lambda *a, **k: ran.append(a)
        ):
            ok = flac2opus.convert_and_verify(
                str(self.flac), 128, self._deps(lambda p: None), True
            )
        self.assertTrue(ok)
        self.assertEqual(ran, [])
        self.assertTrue(self.flac.exists())

    def test_ffmpeg_failure_leaves_only_the_flac(self):
        err = subprocess.CalledProcessError(1, "ffmpeg")
        err.stderr = b"decode boom"
        with mock.patch.object(flac2opus.subprocess, "run", side_effect=err):
            ok = flac2opus.convert_and_verify(
                str(self.flac), 128, self._deps(lambda p: None), False
            )
        self.assertFalse(ok)
        self.assertEqual([p.name for p in self.td.iterdir()], ["01.flac"])

    def test_duration_mismatch_cleans_the_temp_file(self):
        def factory(path):
            return _FakeOpus(self.flac_len + 5.0)

        def fake_run(cmd, **k):
            Path(cmd[-1]).write_bytes(b"partial")

        with mock.patch.object(flac2opus.subprocess, "run", side_effect=fake_run):
            ok = flac2opus.convert_and_verify(
                str(self.flac), 128, self._deps(factory), False
            )
        self.assertFalse(ok)
        self.assertEqual([p.name for p in self.td.iterdir()], ["01.flac"])

    def test_save_failure_cleans_the_temp_file(self):
        def factory(path):
            opus = _FakeOpus(self.flac_len)
            opus.save = lambda: (_ for _ in ()).throw(OSError("disk full"))
            return opus

        def fake_run(cmd, **k):
            Path(cmd[-1]).write_bytes(b"partial")

        with mock.patch.object(flac2opus.subprocess, "run", side_effect=fake_run):
            ok = flac2opus.convert_and_verify(
                str(self.flac), 128, self._deps(factory), False
            )
        self.assertFalse(ok)
        self.assertEqual([p.name for p in self.td.iterdir()], ["01.flac"])

    def test_success_commits_opus_and_retires_flac_without_replaygain(self):
        # Seed a stale FLAC ReplayGain stamp on the copy: it is computed for
        # the lossless stream and must not ride onto the Opus output.
        f = FLAC(str(self.flac))
        f["replaygain_track_gain"] = "-5.00 dB"
        f.save()
        opus = _FakeOpus(self.flac_len)

        def factory(path):
            return opus

        def fake_run(cmd, **k):
            # The .part temp name hides the muxer from extension detection,
            # so the command must select the ogg container explicitly.
            self.assertIn("-f", cmd)
            self.assertEqual(cmd[cmd.index("-f") + 1], "ogg")
            Path(cmd[-1]).write_bytes(b"encoded bytes")

        with mock.patch.object(flac2opus.subprocess, "run", side_effect=fake_run):
            ok = flac2opus.convert_and_verify(
                str(self.flac), 128, self._deps(factory), False
            )
        self.assertTrue(ok)
        self.assertTrue(opus.saved)
        self.assertEqual((self.td / "01.opus").read_bytes(), b"encoded bytes")
        self.assertFalse(self.flac.exists())
        self.assertEqual([p.name for p in self.td.iterdir()], ["01.opus"])
        copied = {k.lower() for k in opus.copied}
        self.assertNotIn("replaygain_track_gain", copied)
        self.assertIn("album", copied)


if __name__ == "__main__":
    unittest.main()
