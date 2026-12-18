"""Tests for `--flac2opus`, the FLAC -> Opus converter (the 6.7.0 fold of
scripts/flac2opus.py, now a launcher). The brain is modes/transcode.py's
convert_flac_to_opus, exercised against a copy of the committed FLAC fixture
with the ffmpeg subprocess mocked (the suite never invokes ffmpeg) and the
Opus container stubbed where a save must be simulated. The safety contract
is the point here: a pre-existing same-stem .opus is never touched, every
failure cleans only the .part temp file and keeps the original FLAC, and the
FLAC's own ReplayGain_* stamps are not copied onto the Opus output."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import time
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mutagen.flac import FLAC

from lattice.modes import transcode
from lattice.modes.transcode import convert_flac_to_opus, run_flac2opus

FIXTURES = Path(__file__).parent / "fixtures" / "library"
FLAC_SRC = FIXTURES / "Aphex Twin" / "Selected Ambient Works" / "01 - Xtal.flac"


class _FakeOpus:
    """The slice of mutagen's OggOpus that convert_flac_to_opus touches."""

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


class ConvertFlacToOpusTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.td = Path(self._tmp.name)
        self.flac = self.td / "01.flac"
        shutil.copy(FLAC_SRC, self.flac)
        self.flac_len = FLAC(str(self.flac)).info.length

    def tearDown(self):
        self._tmp.cleanup()

    def test_pre_existing_same_stem_opus_is_never_touched(self):
        opus = self.td / "01.opus"
        opus.write_bytes(b"PRESERVE ME")
        ran: list = []
        with mock.patch.object(
            transcode.subprocess, "run", side_effect=lambda *a, **k: ran.append(a)
        ):
            ok, err = convert_flac_to_opus(str(self.flac), 128)
        self.assertFalse(ok)
        self.assertIn("already exists", err)
        self.assertEqual(opus.read_bytes(), b"PRESERVE ME")
        self.assertTrue(self.flac.exists())
        self.assertEqual(ran, [])

    def test_ffmpeg_failure_leaves_only_the_flac(self):
        err = subprocess.CalledProcessError(1, "ffmpeg")
        err.stderr = b"decode boom"
        with mock.patch.object(transcode.subprocess, "run", side_effect=err):
            ok, error = convert_flac_to_opus(str(self.flac), 128)
        self.assertFalse(ok)
        self.assertIn("ffmpeg failed", error)
        self.assertEqual([p.name for p in self.td.iterdir()], ["01.flac"])

    def test_duration_mismatch_cleans_the_temp_file(self):
        def factory(path):
            return _FakeOpus(self.flac_len + 5.0)

        def fake_run(cmd, **k):
            Path(cmd[-1]).write_bytes(b"partial")

        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(transcode.subprocess, "run", side_effect=fake_run),
        ):
            ok, error = convert_flac_to_opus(str(self.flac), 128)
        self.assertFalse(ok)
        self.assertIn("duration mismatch", error)
        self.assertEqual([p.name for p in self.td.iterdir()], ["01.flac"])

    def test_save_failure_cleans_the_temp_file(self):
        def factory(path):
            opus = _FakeOpus(self.flac_len)
            opus.save = lambda: (_ for _ in ()).throw(OSError("disk full"))
            return opus

        def fake_run(cmd, **k):
            Path(cmd[-1]).write_bytes(b"partial")

        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(transcode.subprocess, "run", side_effect=fake_run),
        ):
            ok, _error = convert_flac_to_opus(str(self.flac), 128)
        self.assertFalse(ok)
        self.assertEqual([p.name for p in self.td.iterdir()], ["01.flac"])

    def test_failed_source_removal_leaves_both_files(self):
        def encode(cmd, **_kwargs):
            Path(cmd[-1]).write_bytes(b"encoded Opus")

        before = self.flac.read_bytes()
        with (
            mock.patch.object(
                transcode, "OggOpus", return_value=_FakeOpus(self.flac_len)
            ),
            mock.patch.object(transcode.subprocess, "run", side_effect=encode),
            mock.patch.object(
                transcode.os, "remove", side_effect=PermissionError("denied")
            ),
        ):
            ok, error = convert_flac_to_opus(str(self.flac), 128)
        self.assertFalse(ok)
        self.assertIn("Opus committed", error)
        self.assertEqual(self.flac.read_bytes(), before)
        self.assertEqual(self.flac.with_suffix(".opus").read_bytes(), b"encoded Opus")
        self.assertFalse(self.flac.with_suffix(".opus.part").exists())

    def test_success_commits_opus_and_retires_flac_without_replaygain(self):
        # Seed a stale FLAC ReplayGain stamp on the copy: it is computed for
        # the lossless stream and must not ride onto the Opus output.
        f = FLAC(str(self.flac))
        f["replaygain_track_gain"] = "-5.00 dB"
        f.save()
        opus = _FakeOpus(self.flac_len)

        def fake_run(cmd, **k):
            # The .part temp name hides the muxer from extension detection,
            # so the command must select the ogg container explicitly.
            self.assertIn("-f", cmd)
            self.assertEqual(cmd[cmd.index("-f") + 1], "ogg")
            self.assertIn("128k", cmd)
            Path(cmd[-1]).write_bytes(b"encoded bytes")

        with (
            mock.patch.object(transcode, "OggOpus", return_value=opus),
            mock.patch.object(transcode.subprocess, "run", side_effect=fake_run),
        ):
            ok, error = convert_flac_to_opus(str(self.flac), 128)
        self.assertTrue(ok)
        self.assertIsNone(error)
        self.assertTrue(opus.saved)
        self.assertEqual((self.td / "01.opus").read_bytes(), b"encoded bytes")
        self.assertFalse(self.flac.exists())
        self.assertEqual([p.name for p in self.td.iterdir()], ["01.opus"])
        copied = {k.lower() for k in opus.copied}
        self.assertNotIn("replaygain_track_gain", copied)
        self.assertIn("album", copied)

    def test_keep_flac_retires_nothing(self):
        opus = _FakeOpus(self.flac_len)

        def fake_run(cmd, **k):
            Path(cmd[-1]).write_bytes(b"encoded bytes")

        with (
            mock.patch.object(transcode, "OggOpus", return_value=opus),
            mock.patch.object(transcode.subprocess, "run", side_effect=fake_run),
        ):
            ok, _error = convert_flac_to_opus(str(self.flac), 128, keep_flac=True)
        self.assertTrue(ok)
        self.assertTrue((self.td / "01.opus").exists())
        self.assertTrue(self.flac.exists())


class RunFlac2OpusTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.flac = self.root / "01.flac"
        shutil.copy(FLAC_SRC, self.flac)

    def tearDown(self):
        self._tmp.cleanup()

    def test_missing_ffmpeg_refuses_with_exit_2(self):
        with mock.patch.object(transcode.shutil, "which", return_value=None):
            rc = run_flac2opus(self.root, dry_run=True, quiet=True)
        self.assertEqual(rc, 2)

    def test_dry_run_json_is_parseable_and_writes_nothing(self):
        import contextlib
        import io
        import json

        with mock.patch.object(
            transcode.shutil, "which", return_value="/usr/bin/ffmpeg"
        ):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = run_flac2opus(self.root, dry_run=True, quiet=True, json_mode=True)
        self.assertEqual(rc, 0)
        doc = json.loads(buf.getvalue())
        self.assertTrue(doc["dry_run"])
        self.assertEqual(doc["counts"]["scanned"], 1)
        # The dry summary carries the planned count (the stripratings
        # convention); nothing is actually converted under dry_run=True.
        self.assertEqual(doc["counts"]["converted"], 1)
        self.assertTrue(self.flac.exists())
        self.assertFalse((self.root / "01.opus").exists())

    def test_dry_run_counts_skipped_stems(self):
        # The dry-run face of the pre-existing-stem skip; the run-level
        # apply path is pinned by test_apply_commits_writes_log_and_retires_flac
        # and test_commit_failure_cleans_temp_and_other_tracks_still_convert.
        (self.root / "01.opus").write_bytes(b"PRESERVE ME")
        with mock.patch.object(
            transcode.shutil, "which", return_value="/usr/bin/ffmpeg"
        ):
            rc = run_flac2opus(self.root, dry_run=True, quiet=True)
        self.assertEqual(rc, 0)
        self.assertEqual((self.root / "01.opus").read_bytes(), b"PRESERVE ME")

    def test_apply_commits_writes_log_and_retires_flac(self):
        # The run-level happy path: --apply --json exits 0, retires the FLAC,
        # and still writes the timestamped log (quiet and --json applies keep
        # the log; only stdout is suppressed).
        duration = FLAC(self.flac).info.length

        def encode(cmd, **_kwargs):
            Path(cmd[-1]).write_bytes(b"encoded Opus")

        with (
            mock.patch.object(
                transcode.shutil, "which", return_value="/usr/bin/ffmpeg"
            ),
            mock.patch.object(transcode.subprocess, "run", side_effect=encode),
            mock.patch.object(
                transcode,
                "OggOpus",
                side_effect=lambda _path: _FakeOpus(duration),
            ),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            rc = run_flac2opus(self.root, dry_run=False, quiet=True, json_mode=True)
        self.assertEqual(rc, 0)
        self.assertFalse(self.flac.exists())
        self.assertEqual(self.flac.with_suffix(".opus").read_bytes(), b"encoded Opus")
        log = (self.root / "flac2opus.log").read_text(encoding="utf-8")
        self.assertIn("FLAC2OPUS RUN START", log)
        self.assertIn("converted 01.flac -> Opus", log)
        self.assertIn("-> converted 1; 0 skipped stems; 0 error(s).", log)
        self.assertIn('"dry_run": false', out.getvalue())

    def test_zero_planned_apply_never_prompts_and_never_logs(self):
        # Every stem already has its .opus: the never-overwrite rule makes
        # this a clean no-op with no confirmation and no log file (the old
        # flow prompted to "convert 0 files and delete the FLACs").
        (self.root / "01.opus").write_bytes(b"PRESERVE")
        with (
            mock.patch.object(
                transcode.shutil, "which", return_value="/usr/bin/ffmpeg"
            ),
            mock.patch.object(sys.stdin, "isatty", return_value=True),
            mock.patch.object(transcode, "confirm") as confirm,
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            rc = run_flac2opus(self.root, dry_run=False, quiet=True, json_mode=True)
        confirm.assert_not_called()
        self.assertEqual(rc, 0)
        self.assertEqual((self.root / "01.opus").read_bytes(), b"PRESERVE")
        self.assertFalse((self.root / "flac2opus.log").exists())
        doc = json.loads(out.getvalue())
        self.assertEqual(doc["counts"]["converted"], 0)
        self.assertEqual(doc["counts"]["skipped_existing"], 1)

    def test_keep_flac_prompt_describes_keeping(self):
        # The prompt used to claim the FLACs would be deleted whatever
        # --keep-flac said.
        with (
            mock.patch.object(
                transcode.shutil, "which", return_value="/usr/bin/ffmpeg"
            ),
            mock.patch.object(sys.stdin, "isatty", return_value=True),
            mock.patch.object(transcode, "confirm", return_value=False) as confirm,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = run_flac2opus(self.root, dry_run=False, keep_flac=True, quiet=True)
        self.assertEqual(rc, 0)
        prompt = confirm.call_args.args[0]
        self.assertIn("keeping the original FLACs", prompt)
        self.assertNotIn("delete", prompt)

    def test_quiet_apply_writes_log_but_no_stdout(self):
        # The quiet leak: banners, the per-file log lines, and the summary
        # all reached stdout under --quiet; only the log file may.
        duration = FLAC(self.flac).info.length

        def encode(cmd, **_kwargs):
            Path(cmd[-1]).write_bytes(b"encoded Opus")

        with (
            mock.patch.object(
                transcode.shutil, "which", return_value="/usr/bin/ffmpeg"
            ),
            mock.patch.object(transcode.subprocess, "run", side_effect=encode),
            mock.patch.object(
                transcode,
                "OggOpus",
                side_effect=lambda _path: _FakeOpus(duration),
            ),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            rc = run_flac2opus(self.root, dry_run=False, quiet=True)
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), "")
        log = (self.root / "flac2opus.log").read_text(encoding="utf-8")
        self.assertIn("FLAC2OPUS RUN START", log)
        self.assertIn("converted 01.flac -> Opus", log)

    def test_launcher_yes_forwards_assume_yes(self):
        import importlib.util

        script = Path(__file__).parents[1] / "scripts" / "flac2opus.py"
        spec = importlib.util.spec_from_file_location("flac2opus_launcher", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.object(transcode, "run_flac2opus", return_value=0) as run,
            contextlib.redirect_stderr(io.StringIO()),
            mock.patch.object(sys, "argv", ["flac2opus.py", td, "-y"]),
        ):
            rc = mod.main()
        self.assertEqual(rc, 0)
        self.assertIs(run.call_args.kwargs.get("assume_yes"), True)

    def test_commit_failure_cleans_temp_and_other_tracks_still_convert(self):
        other = self.root / "02.flac"
        shutil.copy(FLAC_SRC, other)
        before = self.flac.read_bytes()
        duration = FLAC(self.flac).info.length
        replace = transcode.os.replace

        def selective_replace(tmp, target):
            if Path(target).stem == "01":
                raise OSError("disk full")
            replace(tmp, target)

        def encode(cmd, **_kwargs):
            Path(cmd[-1]).write_bytes(b"encoded Opus")

        with (
            mock.patch.object(
                transcode.shutil, "which", return_value="/usr/bin/ffmpeg"
            ),
            mock.patch.object(transcode.subprocess, "run", side_effect=encode),
            mock.patch.object(
                transcode, "OggOpus", side_effect=lambda _path: _FakeOpus(duration)
            ),
            mock.patch.object(transcode.os, "replace", side_effect=selective_replace),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            rc = run_flac2opus(self.root, dry_run=False, quiet=True, json_mode=True)
        self.assertEqual(rc, 1)
        counts = json.loads(out.getvalue())["counts"]
        self.assertEqual((counts["converted"], counts["errors"]), (1, 1))
        self.assertEqual(self.flac.read_bytes(), before)
        self.assertFalse(self.flac.with_suffix(".opus.part").exists())
        self.assertFalse(self.flac.with_suffix(".opus").exists())
        self.assertFalse(other.exists())
        self.assertEqual(other.with_suffix(".opus").read_bytes(), b"encoded Opus")


class MirrorModeTests(unittest.TestCase):
    """The --dest mirror face (issue #56): a 1:1 Opus tree outside the root,
    sources never removed, existing mirrors skipped, --refresh re-encodes on
    a newer source, and a dest inside the root refuses."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "Music"
        self.album = self.root / "A" / "Album"
        self.album.mkdir(parents=True)
        self.flac = self.album / "01.flac"
        shutil.copy(FLAC_SRC, self.flac)
        self.dest = Path(self._tmp.name) / "Mirror"
        self.duration = FLAC(str(self.flac)).info.length

    def tearDown(self):
        self._tmp.cleanup()

    def _encode(self):
        def encode(cmd, **_kwargs):
            Path(cmd[-1]).write_bytes(b"encoded Opus")

        import contextlib as _cl

        @_cl.contextmanager
        def _stack():
            with (
                mock.patch.object(
                    transcode.shutil, "which", return_value="/usr/bin/ffmpeg"
                ),
                mock.patch.object(transcode.subprocess, "run", side_effect=encode),
                mock.patch.object(
                    transcode,
                    "OggOpus",
                    side_effect=lambda p: _FakeOpus(self.duration),
                ),
            ):
                yield

        return _stack()

    def test_dest_inside_root_refuses(self):
        rc = run_flac2opus(
            self.root, dry_run=True, quiet=True, dest=str(self.root / "mirror")
        )
        self.assertEqual(rc, 2)

    def test_mirror_builds_the_tree_and_keeps_sources(self):
        with self._encode(), contextlib.redirect_stdout(io.StringIO()):
            rc = run_flac2opus(
                self.root,
                dry_run=False,
                quiet=True,
                json_mode=True,
                dest=str(self.dest),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(
            (self.dest / "A" / "Album" / "01.opus").read_bytes(), b"encoded Opus"
        )
        # The archival source is never removed, whatever keep_flac says.
        self.assertTrue(self.flac.exists())

    def test_rerun_skips_and_refresh_reencodes(self):
        with self._encode(), contextlib.redirect_stdout(io.StringIO()):
            run_flac2opus(self.root, dry_run=False, quiet=True, dest=str(self.dest))
        out = self.dest / "A" / "Album" / "01.opus"
        out.write_bytes(b"OLD MIRROR")
        # Without --refresh the existing mirror wins.
        with (
            mock.patch.object(
                transcode.shutil, "which", return_value="/usr/bin/ffmpeg"
            ),
            mock.patch.object(transcode.subprocess, "run") as run,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = run_flac2opus(
                self.root, dry_run=False, quiet=True, dest=str(self.dest)
            )
        self.assertEqual(rc, 0)
        run.assert_not_called()
        self.assertEqual(out.read_bytes(), b"OLD MIRROR")
        # With --refresh and a newer source, the mirror is re-encoded.
        time.sleep(0.02)
        self.flac.write_bytes(FLAC_SRC.read_bytes())
        os.utime(self.flac, (time.time() + 5, time.time() + 5))
        with self._encode(), contextlib.redirect_stdout(io.StringIO()):
            rc = run_flac2opus(
                self.root,
                dry_run=False,
                quiet=True,
                dest=str(self.dest),
                refresh=True,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(out.read_bytes(), b"encoded Opus")

    def test_where_targets_albums_granularly(self):
        from lattice.modes.playlists import compile_where

        with self._encode(), contextlib.redirect_stdout(io.StringIO()):
            rc = run_flac2opus(
                self.root,
                dry_run=False,
                quiet=True,
                dest=str(self.dest),
                where=compile_where("artist == 'Nobody'"),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(list(self.dest.rglob("*.opus")), [])


if __name__ == "__main__":
    unittest.main()
