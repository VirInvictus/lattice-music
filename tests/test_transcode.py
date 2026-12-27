"""Tests for `--flac2opus`, the FLAC -> Opus converter (the 6.7.0 fold of
scripts/flac2opus.py, now a launcher, hardened for byte-level safety in #64).

The brain is modes/transcode.py's convert_flac_to_opus, exercised against a
copy of the committed FLAC fixture with the ffmpeg subprocess mocked (the
suite never invokes ffmpeg) and the Opus container stubbed where a save must
be simulated. The safety contract is the point here:
  - unique exclusive same-directory staging per run;
  - atomic no-clobber publication (os.link) refusing late destination races
    and refusing unproven replace fallback;
  - source byte identity captured up front and re-verified before retirement
    under safe boundaries;
  - post-tag-save candidate verification (duration, metadata coverage,
    independent decode check, fsync, full SHA-256 digest);
  - explicit bounded mirror --refresh replace without pre-deletion."""

import contextlib
import errno
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from mutagen.flac import FLAC

from lattice.modes import transcode
from lattice.modes.transcode import (
    TranscodeReceipt,
    convert_flac_to_opus,
    run_flac2opus,
)

FIXTURES = Path(__file__).parent / "fixtures" / "library"
FLAC_SRC = FIXTURES / "Aphex Twin" / "Selected Ambient Works" / "01 - Xtal.flac"


class _FakeOpus:
    """The slice of mutagen's OggOpus that convert_flac_to_opus touches,
    including post-save metadata verification reads."""

    def __init__(self, length):
        self.info = type("Info", (), {"length": length})()
        self.saved = False
        self.copied: dict[str, list[str]] = {}
        self._pictures: list[str] = []

    def get(self, key, default=None):
        if key == "metadata_block_picture":
            return self._pictures
        return self.copied.get(key, default)

    def items(self):
        out = list(self.copied.items())
        if self._pictures:
            out.append(("metadata_block_picture", list(self._pictures)))
        return out

    def __setitem__(self, key, value):
        if key == "metadata_block_picture":
            self._pictures = list(value)
        else:
            self.copied[key] = list(value)

    def save(self):
        self.saved = True


def _fake_opus_store(length: float):
    """Return a factory matching mutagen's per-path OggOpus state so the
    post-save re-open reads back what save() persisted."""
    by_path: dict[str, _FakeOpus] = {}

    def factory(path: str) -> _FakeOpus:
        if path not in by_path:
            by_path[path] = _FakeOpus(length)
        return by_path[path]

    return factory, by_path


def _make_ffmpeg_mock(
    payload: bytes = b"encoded Opus", *, on_encode=None, on_decode=None
):
    """Handle both ffmpeg invocations in convert_flac_to_opus:
    - encode: `-c:a libopus ... <tmp_path>`
    - decode verify: `-v error -i <tmp_path> -f null -`"""

    def fake_run(cmd, **_kwargs):
        if "-f" in cmd and cmd[cmd.index("-f") + 1] == "null":
            if on_decode is not None:
                return on_decode(cmd)
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        if on_encode is not None:
            on_encode(cmd)
        else:
            Path(cmd[-1]).write_bytes(payload)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    return fake_run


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
        receipts: list[TranscodeReceipt] = []
        with mock.patch.object(
            transcode.subprocess, "run", side_effect=lambda *a, **k: ran.append(a)
        ):
            ok, err = convert_flac_to_opus(str(self.flac), 128, receipt_out=receipts)
        self.assertFalse(ok)
        self.assertIn("already exists", err)
        self.assertEqual(opus.read_bytes(), b"PRESERVE ME")
        self.assertTrue(self.flac.exists())
        self.assertEqual(ran, [])
        self.assertEqual(receipts[0].status, "skipped_existing")

    def test_ffmpeg_failure_leaves_only_the_flac(self):
        err = subprocess.CalledProcessError(1, "ffmpeg")
        err.stderr = b"decode boom"
        with mock.patch.object(transcode.subprocess, "run", side_effect=err):
            ok, error = convert_flac_to_opus(str(self.flac), 128)
        self.assertFalse(ok)
        self.assertIn("ffmpeg failed", error)
        self.assertEqual([p.name for p in self.td.iterdir()], ["01.flac"])

    def test_duration_mismatch_cleans_the_temp_file(self):
        factory, _ = _fake_opus_store(self.flac_len + 5.0)
        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(
                transcode.subprocess,
                "run",
                side_effect=_make_ffmpeg_mock(b"partial"),
            ),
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

        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(
                transcode.subprocess,
                "run",
                side_effect=_make_ffmpeg_mock(b"partial"),
            ),
        ):
            ok, _error = convert_flac_to_opus(str(self.flac), 128)
        self.assertFalse(ok)
        self.assertEqual([p.name for p in self.td.iterdir()], ["01.flac"])

    def test_metadata_verification_failure_cleans_stage_and_preserves_flac(self):
        # First open accepts tags and claims save succeeded; second open
        # (post-save verification) sees an empty tag map as if save dropped tags.
        calls = 0

        def factory(_path):
            nonlocal calls
            calls += 1
            return _FakeOpus(self.flac_len)

        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(
                transcode.subprocess, "run", side_effect=_make_ffmpeg_mock()
            ),
        ):
            ok, error = convert_flac_to_opus(str(self.flac), 128)
        self.assertFalse(ok)
        self.assertIn("metadata verification failed", error)
        self.assertEqual([p.name for p in self.td.iterdir()], ["01.flac"])

    def test_equal_duration_corrupt_candidate_rejected_by_decode_check(self):
        # Equal duration and valid tags are not enough: an independent decode
        # error (either nonzero exit or error-level stderr) must fail closed.
        factory, _ = _fake_opus_store(self.flac_len)
        receipts: list[TranscodeReceipt] = []

        def corrupt_decode(cmd):
            return subprocess.CompletedProcess(
                cmd, 0, b"", b"[opus @ 0x1] Error parsing Opus packet header\n"
            )

        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(
                transcode.subprocess,
                "run",
                side_effect=_make_ffmpeg_mock(on_decode=corrupt_decode),
            ),
        ):
            ok, error = convert_flac_to_opus(str(self.flac), 128, receipt_out=receipts)
        self.assertFalse(ok)
        self.assertIn("decode verification", error)
        self.assertFalse(receipts[0].decode_verified)
        self.assertTrue(receipts[0].metadata_verified)
        self.assertEqual([p.name for p in self.td.iterdir()], ["01.flac"])

        # Nonzero exit on decode also fails closed.
        receipts2: list[TranscodeReceipt] = []

        def failing_decode(cmd):
            err = subprocess.CalledProcessError(1, cmd)
            err.stderr = b"Invalid data found when processing input"
            raise err

        factory2, _ = _fake_opus_store(self.flac_len)
        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory2),
            mock.patch.object(
                transcode.subprocess,
                "run",
                side_effect=_make_ffmpeg_mock(on_decode=failing_decode),
            ),
        ):
            ok2, error2 = convert_flac_to_opus(
                str(self.flac), 128, receipt_out=receipts2
            )
        self.assertFalse(ok2)
        self.assertIn("candidate decode verification failed", error2)
        self.assertEqual([p.name for p in self.td.iterdir()], ["01.flac"])

    def test_unique_staging_paths_across_two_concurrent_runs(self):
        # Two concurrent runs targeting the same stem must allocate distinct
        # staging files in the same directory; one publishes atomically while
        # the second hits no-clobber and leaves the first's output intact.
        staging_paths: list[str] = []
        barrier = threading.Barrier(2, timeout=5)
        lock = threading.Lock()
        factory, _ = _fake_opus_store(self.flac_len)

        def encode(cmd):
            tmp = cmd[-1]
            with lock:
                staging_paths.append(tmp)
            Path(tmp).write_bytes(f"run-{os.path.basename(tmp)}".encode())
            barrier.wait()

        results: list[tuple[bool, str | None]] = []

        def worker():
            res = convert_flac_to_opus(str(self.flac), 128, keep_flac=True)
            with lock:
                results.append(res)

        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(
                transcode.subprocess,
                "run",
                side_effect=_make_ffmpeg_mock(on_encode=encode),
            ),
        ):
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join()
            t2.join()

        self.assertEqual(len(staging_paths), 2)
        self.assertNotEqual(staging_paths[0], staging_paths[1])
        for p in staging_paths:
            self.assertEqual(Path(p).parent, self.td)
            self.assertNotEqual(Path(p).name, "01.opus.part")
            self.assertFalse(Path(p).exists())
        oks = [ok for ok, _err in results]
        self.assertEqual(sorted(oks), [False, True])
        self.assertTrue((self.td / "01.opus").exists())
        self.assertTrue(self.flac.exists())

    def test_late_destination_collision_refuses_and_preserves_both(self):
        # Destination does not exist at the initial check, then arrives right
        # before commit (the TOCTOU race seam). Atomic no-clobber must refuse,
        # keep the late destination untouched, clean the stage, and keep FLAC.
        factory, _ = _fake_opus_store(self.flac_len)
        opus_target = self.td / "01.opus"
        receipts: list[TranscodeReceipt] = []

        def encode_then_race(cmd):
            Path(cmd[-1]).write_bytes(b"my newly encoded opus")
            opus_target.write_bytes(b"LATE ARRIVAL DEST")

        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(
                transcode.subprocess,
                "run",
                side_effect=_make_ffmpeg_mock(on_encode=encode_then_race),
            ),
        ):
            ok, error = convert_flac_to_opus(str(self.flac), 128, receipt_out=receipts)
        self.assertFalse(ok)
        self.assertIn("no-clobber refused", error)
        self.assertEqual(opus_target.read_bytes(), b"LATE ARRIVAL DEST")
        self.assertTrue(self.flac.exists())
        self.assertEqual(
            receipts[0].recovery_status, "late_collision_dest_and_source_preserved"
        )
        self.assertEqual(
            sorted(p.name for p in self.td.iterdir()), ["01.flac", "01.opus"]
        )

    def test_unsupported_link_refuses_unproven_replace_fallback(self):
        factory, _ = _fake_opus_store(self.flac_len)
        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(
                transcode.subprocess, "run", side_effect=_make_ffmpeg_mock()
            ),
            mock.patch.object(
                transcode.os,
                "link",
                side_effect=OSError(errno.EOPNOTSUPP, "Operation not supported"),
            ),
            mock.patch.object(transcode.os, "replace") as replace_mock,
        ):
            ok, error = convert_flac_to_opus(str(self.flac), 128)
        self.assertFalse(ok)
        self.assertIn("refusing unproven replace fallback", error)
        replace_mock.assert_not_called()
        self.assertTrue(self.flac.exists())
        self.assertFalse((self.td / "01.opus").exists())
        self.assertEqual([p.name for p in self.td.iterdir()], ["01.flac"])

    def test_source_replaced_same_size_refuses_retirement(self):
        # Replace the FLAC mid-conversion with different bytes of the exact
        # same length (defeating a size-only check). Opus commits, but exact
        # source digest verification refuses retirement and keeps the new FLAC.
        orig_bytes = self.flac.read_bytes()
        mutated_bytes = bytearray(orig_bytes)
        mutated_bytes[-1] ^= 0xFF
        mutated = bytes(mutated_bytes)
        self.assertEqual(len(mutated), len(orig_bytes))

        factory, _ = _fake_opus_store(self.flac_len)
        receipts: list[TranscodeReceipt] = []

        def encode_and_swap_source(cmd):
            Path(cmd[-1]).write_bytes(b"encoded Opus")
            self.flac.write_bytes(mutated)

        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(
                transcode.subprocess,
                "run",
                side_effect=_make_ffmpeg_mock(on_encode=encode_and_swap_source),
            ),
        ):
            ok, error = convert_flac_to_opus(str(self.flac), 128, receipt_out=receipts)
        self.assertFalse(ok)
        self.assertIn("source retirement refused", error)
        self.assertEqual(self.flac.read_bytes(), mutated)
        self.assertEqual((self.td / "01.opus").read_bytes(), b"encoded Opus")
        self.assertFalse(receipts[0].source_verified_before_retire)
        self.assertFalse(receipts[0].source_retired)
        self.assertEqual(receipts[0].recovery_status, "source_retained_mismatch")

    def test_interrupted_commit_retains_source_and_reports_recovery(self):
        # Simulate failure after os.link placed the Opus destination (during
        # staging unlink). Must fail closed: keep Opus, retain FLAC, report
        # exact recovery status and remaining staged path.
        factory, _ = _fake_opus_store(self.flac_len)
        receipts: list[TranscodeReceipt] = []
        before = self.flac.read_bytes()

        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(
                transcode.subprocess, "run", side_effect=_make_ffmpeg_mock()
            ),
            mock.patch.object(
                transcode.os, "unlink", side_effect=OSError("io interrupted")
            ),
        ):
            ok, error = convert_flac_to_opus(str(self.flac), 128, receipt_out=receipts)
        self.assertFalse(ok)
        self.assertIn("interrupted commit", error)
        self.assertEqual(self.flac.read_bytes(), before)
        self.assertEqual((self.td / "01.opus").read_bytes(), b"encoded Opus")
        self.assertFalse(receipts[0].source_retired)
        self.assertEqual(
            receipts[0].recovery_status, "commit_interrupted_source_retained"
        )
        self.assertIsNotNone(receipts[0].staged_path)
        self.assertTrue(Path(receipts[0].staged_path).exists())

    def test_failed_source_removal_leaves_both_files(self):
        before = self.flac.read_bytes()
        factory, _ = _fake_opus_store(self.flac_len)
        receipts: list[TranscodeReceipt] = []
        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(
                transcode.subprocess, "run", side_effect=_make_ffmpeg_mock()
            ),
            mock.patch.object(
                transcode.os, "remove", side_effect=PermissionError("denied")
            ),
        ):
            ok, error = convert_flac_to_opus(str(self.flac), 128, receipt_out=receipts)
        self.assertFalse(ok)
        self.assertIn("Opus committed", error)
        self.assertEqual(self.flac.read_bytes(), before)
        self.assertEqual(self.flac.with_suffix(".opus").read_bytes(), b"encoded Opus")
        self.assertEqual(
            receipts[0].recovery_status, "opus_committed_source_remove_failed"
        )
        self.assertTrue(receipts[0].source_verified_before_retire)
        self.assertFalse(receipts[0].source_retired)

    def test_post_unlink_dir_fsync_failure_reports_source_retired_honestly(self):
        factory, _ = _fake_opus_store(self.flac_len)
        receipts: list[TranscodeReceipt] = []
        fsync_calls = 0
        real_fsync_dir = transcode._fsync_dir

        def fail_second_fsync_dir(dir_path):
            nonlocal fsync_calls
            fsync_calls += 1
            if fsync_calls == 2:
                raise OSError("dir fsync failed after unlink")
            real_fsync_dir(dir_path)

        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(
                transcode.subprocess, "run", side_effect=_make_ffmpeg_mock()
            ),
            mock.patch.object(
                transcode, "_fsync_dir", side_effect=fail_second_fsync_dir
            ),
        ):
            ok, error = convert_flac_to_opus(str(self.flac), 128, receipt_out=receipts)
        self.assertFalse(ok)
        self.assertIn("source FLAC removed", error)
        self.assertFalse(self.flac.exists())
        self.assertTrue(receipts[0].source_retired)
        self.assertEqual(receipts[0].recovery_status, "source_retired_dir_fsync_failed")

    def test_output_inherits_source_permissions_and_root_boundary_handles_slash(self):
        os.chmod(self.flac, 0o644)
        factory, _ = _fake_opus_store(self.flac_len)
        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(
                transcode.subprocess, "run", side_effect=_make_ffmpeg_mock()
            ),
        ):
            ok, error = convert_flac_to_opus(
                str(self.flac), 128, keep_flac=True, safe_root="/"
            )
        self.assertTrue(ok, error)
        mode = os.stat(self.td / "01.opus").st_mode & 0o777
        self.assertEqual(mode, 0o644)
        self.assertTrue(transcode._is_within_root(str(self.flac), "/"))

    def test_empty_expected_source_digest_sentinel_fails_closed(self):
        # A plan-time unreadable source passes "" rather than None so the
        # worker never skips the pre-encode digest check.
        ok, error = convert_flac_to_opus(str(self.flac), 128, expected_source_sha256="")
        self.assertFalse(ok)
        self.assertIn("changed after planning", error)
        self.assertTrue(self.flac.exists())
        self.assertFalse((self.td / "01.opus").exists())

    def test_success_commits_opus_and_retires_flac_with_exact_receipt(self):
        # Seed a stale FLAC ReplayGain stamp on the copy: it is computed for
        # the lossless stream and must not ride onto the Opus output.
        f = FLAC(str(self.flac))
        f["replaygain_track_gain"] = "-5.00 dB"
        f.save()
        src_sha = hashlib.sha256(self.flac.read_bytes()).hexdigest()
        factory, store = _fake_opus_store(self.flac_len)
        receipts: list[TranscodeReceipt] = []

        def check_encode(cmd):
            self.assertIn("-f", cmd)
            self.assertEqual(cmd[cmd.index("-f") + 1], "ogg")
            self.assertIn("128k", cmd)
            Path(cmd[-1]).write_bytes(b"encoded bytes")

        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(
                transcode.subprocess,
                "run",
                side_effect=_make_ffmpeg_mock(on_encode=check_encode),
            ),
        ):
            ok, error = convert_flac_to_opus(
                str(self.flac), 128, safe_root=str(self.td), receipt_out=receipts
            )
        self.assertTrue(ok)
        self.assertIsNone(error)
        opus = next(iter(store.values()))
        self.assertTrue(opus.saved)
        self.assertEqual((self.td / "01.opus").read_bytes(), b"encoded bytes")
        self.assertFalse(self.flac.exists())
        self.assertEqual([p.name for p in self.td.iterdir()], ["01.opus"])
        copied = {k.lower() for k in opus.copied}
        self.assertNotIn("replaygain_track_gain", copied)
        self.assertIn("album", copied)

        r = receipts[0]
        self.assertEqual(r.status, "converted")
        self.assertEqual(r.derivative_kind, "lossy_opus")
        self.assertFalse(r.lossless_equivalent)
        self.assertEqual(r.source_sha256, src_sha)
        self.assertEqual(
            r.candidate_sha256, hashlib.sha256(b"encoded bytes").hexdigest()
        )
        self.assertTrue(r.decode_verified)
        self.assertTrue(r.metadata_verified)
        self.assertTrue(r.source_verified_before_retire)
        self.assertTrue(r.source_retired)
        self.assertFalse(r.no_size_reduction)
        self.assertEqual(r.recovery_status, "clean")

    def test_no_size_reduction_reported_honestly(self):
        # When an Opus encode is larger than or equal to the FLAC source,
        # receipt.no_size_reduction is True.
        factory, _ = _fake_opus_store(self.flac_len)
        receipts: list[TranscodeReceipt] = []
        big_payload = b"X" * (self.flac.stat().st_size + 64)
        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(
                transcode.subprocess,
                "run",
                side_effect=_make_ffmpeg_mock(big_payload),
            ),
        ):
            ok, error = convert_flac_to_opus(
                str(self.flac), 128, keep_flac=True, receipt_out=receipts
            )
        self.assertTrue(ok)
        self.assertIsNone(error)
        self.assertTrue(receipts[0].no_size_reduction)
        self.assertFalse(receipts[0].lossless_equivalent)
        self.assertTrue(self.flac.exists())

    def test_keep_flac_retires_nothing_and_boundary_refuses_foreign_retire(self):
        factory, _ = _fake_opus_store(self.flac_len)
        receipts: list[TranscodeReceipt] = []
        with (
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(
                transcode.subprocess,
                "run",
                side_effect=_make_ffmpeg_mock(b"encoded bytes"),
            ),
        ):
            ok, _error = convert_flac_to_opus(
                str(self.flac), 128, keep_flac=True, receipt_out=receipts
            )
        self.assertTrue(ok)
        self.assertTrue((self.td / "01.opus").exists())
        self.assertTrue(self.flac.exists())
        self.assertFalse(receipts[0].source_retired)
        self.assertEqual(receipts[0].recovery_status, "source_preserved")

        # Symlinked source under retirement policy is refused before encoding.
        sub = self.td / "sub"
        sub.mkdir()
        link = sub / "linked.flac"
        os.symlink(self.flac, link)
        ran: list = []
        with mock.patch.object(
            transcode.subprocess, "run", side_effect=lambda *a, **k: ran.append(a)
        ):
            ok_sym, err_sym = convert_flac_to_opus(
                str(link), 128, keep_flac=False, safe_root=str(sub)
            )
        self.assertFalse(ok_sym)
        self.assertIn("symlinked source FLAC", err_sym)
        self.assertEqual(ran, [])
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
        self.assertEqual(doc["counts"]["converted"], 1)
        self.assertTrue(self.flac.exists())
        self.assertFalse((self.root / "01.opus").exists())

    def test_dry_run_counts_skipped_stems(self):
        (self.root / "01.opus").write_bytes(b"PRESERVE ME")
        with mock.patch.object(
            transcode.shutil, "which", return_value="/usr/bin/ffmpeg"
        ):
            rc = run_flac2opus(self.root, dry_run=True, quiet=True)
        self.assertEqual(rc, 0)
        self.assertEqual((self.root / "01.opus").read_bytes(), b"PRESERVE ME")

    def test_apply_commits_writes_log_and_retires_flac(self):
        duration = FLAC(self.flac).info.length
        factory, _ = _fake_opus_store(duration)

        with (
            mock.patch.object(
                transcode.shutil, "which", return_value="/usr/bin/ffmpeg"
            ),
            mock.patch.object(
                transcode.subprocess, "run", side_effect=_make_ffmpeg_mock()
            ),
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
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
        doc = json.loads(out.getvalue())
        self.assertFalse(doc["dry_run"])
        self.assertEqual(len(doc["receipts"]), 1)
        self.assertTrue(doc["receipts"][0]["decode_verified"])
        self.assertFalse(doc["receipts"][0]["lossless_equivalent"])

    def test_zero_planned_apply_never_prompts_and_never_logs(self):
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
        duration = FLAC(self.flac).info.length
        factory, _ = _fake_opus_store(duration)

        with (
            mock.patch.object(
                transcode.shutil, "which", return_value="/usr/bin/ffmpeg"
            ),
            mock.patch.object(
                transcode.subprocess, "run", side_effect=_make_ffmpeg_mock()
            ),
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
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
        factory, _ = _fake_opus_store(duration)
        real_link = transcode.os.link

        def selective_link(tmp, target):
            if Path(target).stem == "01":
                raise OSError("disk full")
            real_link(tmp, target)

        with (
            mock.patch.object(
                transcode.shutil, "which", return_value="/usr/bin/ffmpeg"
            ),
            mock.patch.object(
                transcode.subprocess, "run", side_effect=_make_ffmpeg_mock()
            ),
            mock.patch.object(transcode, "OggOpus", side_effect=factory),
            mock.patch.object(transcode.os, "link", side_effect=selective_link),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            rc = run_flac2opus(self.root, dry_run=False, quiet=True, json_mode=True)
        self.assertEqual(rc, 1)
        counts = json.loads(out.getvalue())["counts"]
        self.assertEqual((counts["converted"], counts["errors"]), (1, 1))
        self.assertEqual(self.flac.read_bytes(), before)
        self.assertFalse(self.flac.with_suffix(".opus").exists())
        self.assertFalse(list(self.root.glob("*.part")))
        self.assertFalse(other.exists())
        self.assertEqual(other.with_suffix(".opus").read_bytes(), b"encoded Opus")


class MirrorModeTests(unittest.TestCase):
    """The --dest mirror face (issue #56 + #64 bounded explicit refresh)."""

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

    def _encode(self, payload: bytes = b"encoded Opus", *, on_encode=None):
        factory, _ = _fake_opus_store(self.duration)

        @contextlib.contextmanager
        def _stack():
            with (
                mock.patch.object(
                    transcode.shutil, "which", return_value="/usr/bin/ffmpeg"
                ),
                mock.patch.object(
                    transcode.subprocess,
                    "run",
                    side_effect=_make_ffmpeg_mock(payload, on_encode=on_encode),
                ),
                mock.patch.object(transcode, "OggOpus", side_effect=factory),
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
        self.assertTrue(self.flac.exists())

    def test_rerun_skips_and_refresh_reencodes_atomically(self):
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
        # With --refresh and a newer source, the mirror is replaced explicitly.
        time.sleep(0.02)
        self.flac.write_bytes(FLAC_SRC.read_bytes())
        os.utime(self.flac, (time.time() + 5, time.time() + 5))
        with (
            self._encode(b"NEW MIRROR"),
            contextlib.redirect_stdout(io.StringIO()) as buf,
        ):
            rc = run_flac2opus(
                self.root,
                dry_run=False,
                quiet=True,
                json_mode=True,
                dest=str(self.dest),
                refresh=True,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(out.read_bytes(), b"NEW MIRROR")
        doc = json.loads(buf.getvalue())
        self.assertEqual(doc["counts"]["refreshed"], 1)
        self.assertEqual(doc["receipts"][0]["replace_mode"], "explicit_mirror_replace")
        self.assertEqual(doc["receipts"][0]["status"], "refreshed")

    def test_refresh_failure_preserves_prior_mirror_file(self):
        # Mirror --refresh must never pre-delete the existing mirror file
        # before the replacement encodes and verifies.
        with self._encode(), contextlib.redirect_stdout(io.StringIO()):
            run_flac2opus(self.root, dry_run=False, quiet=True, dest=str(self.dest))
        out = self.dest / "A" / "Album" / "01.opus"
        out.write_bytes(b"KEEP EXISTING MIRROR")
        os.utime(self.flac, (time.time() + 5, time.time() + 5))
        err = subprocess.CalledProcessError(1, "ffmpeg")
        err.stderr = b"encode failed"
        with (
            mock.patch.object(
                transcode.shutil, "which", return_value="/usr/bin/ffmpeg"
            ),
            mock.patch.object(transcode.subprocess, "run", side_effect=err),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = run_flac2opus(
                self.root,
                dry_run=False,
                quiet=True,
                dest=str(self.dest),
                refresh=True,
            )
        self.assertEqual(rc, 1)
        self.assertEqual(out.read_bytes(), b"KEEP EXISTING MIRROR")

    def test_refresh_refuses_if_mirror_target_changed_concurrently(self):
        with self._encode(), contextlib.redirect_stdout(io.StringIO()):
            run_flac2opus(self.root, dry_run=False, quiet=True, dest=str(self.dest))
        out = self.dest / "A" / "Album" / "01.opus"
        out.write_bytes(b"PRIOR MIRROR")
        os.utime(self.flac, (time.time() + 5, time.time() + 5))

        def encode_and_mutate_mirror(cmd):
            Path(cmd[-1]).write_bytes(b"MY REFRESH")
            out.write_bytes(b"CONCURRENT EXTERNAL WRITE")

        with (
            self._encode(on_encode=encode_and_mutate_mirror),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = run_flac2opus(
                self.root,
                dry_run=False,
                quiet=True,
                dest=str(self.dest),
                refresh=True,
            )
        self.assertEqual(rc, 1)
        self.assertEqual(out.read_bytes(), b"CONCURRENT EXTERNAL WRITE")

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
