"""Tests for `--manifest` and `--verifyManifest`, the read-only portable audio
preservation manifest and baseline/replica verifier (issue #63)."""

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mutagen.flac import FLAC
from mutagen.id3 import ID3, TIT2

from lattice import cli
from lattice.modes import preservation
from lattice.modes.preservation import (
    MANIFEST_SCHEMA,
    MANIFEST_SCHEMA_VERSION,
    build_manifest,
    compare_manifests,
    run_manifest,
    run_verify_manifest,
)

FIXTURES = Path(__file__).parent / "fixtures" / "library"
FLAC_SRC = FIXTURES / "Aphex Twin" / "Selected Ambient Works" / "01 - Xtal.flac"
MP3_SRC = FIXTURES / "Cursive" / "Domestica" / "01 - The Casualty.mp3"


class _FakePopen:
    def __init__(self, stdout_bytes: bytes, stderr_bytes: bytes = b"", rc: int = 0):
        self.stdout = io.BytesIO(stdout_bytes)
        self.stderr = io.BytesIO(stderr_bytes)
        self.returncode = rc
        self.killed = False

    def wait(self):
        return self.returncode

    def kill(self):
        self.killed = True


class PreservationManifestTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.td = Path(self._tmp.name)
        self.root = self.td / "Music"
        self.album = self.root / "Aphex Twin" / "Selected Ambient Works"
        self.album.mkdir(parents=True)
        self.flac = self.album / "01 - Xtal.flac"
        shutil.copy(FLAC_SRC, self.flac)

        self.mp3_album = self.root / "Cursive" / "Domestica"
        self.mp3_album.mkdir(parents=True)
        self.mp3 = self.mp3_album / "01 - The Casualty.mp3"
        shutil.copy(MP3_SRC, self.mp3)

    def tearDown(self):
        self._tmp.cleanup()

    def test_same_size_same_mtime_byte_drift_is_caught(self):
        # Flip one byte in the middle of the FLAC and restore the original
        # mtime and exact byte length: durable fixity must catch it.
        baseline = build_manifest(str(self.root), quiet=True)
        st = self.flac.stat()
        raw = bytearray(self.flac.read_bytes())
        raw[-10] ^= 0xFF
        self.flac.write_bytes(bytes(raw))
        os.utime(self.flac, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(self.flac.stat().st_size, st.st_size)
        self.assertEqual(self.flac.stat().st_mtime_ns, st.st_mtime_ns)

        current = build_manifest(str(self.root), quiet=True)
        res = compare_manifests(baseline, current)
        self.assertEqual(res["status"], "changed")
        self.assertEqual(res["counts"]["changed"], 1)
        self.assertEqual(res["changed"][0]["detail_class"], "content_changed")
        self.assertIn("same-size byte drift", res["changed"][0]["reason"])

    def test_retag_changes_whole_file_but_preserves_encoded_stream(self):
        baseline = build_manifest(str(self.root), quiet=True)

        # Retag both the MP3 (ID3) and the FLAC (VorbisComment): whole-file
        # SHA-256 must change while parsed encoded-stream SHA-256 stays equal.
        tags = ID3(str(self.mp3))
        tags.add(TIT2(encoding=3, text="So What (Retagged)"))
        tags.save()

        flac = FLAC(str(self.flac))
        flac["title"] = ["Xtal (Retagged)"]
        flac.save()

        current = build_manifest(str(self.root), quiet=True)
        res = compare_manifests(baseline, current)
        self.assertEqual(res["status"], "changed")
        self.assertEqual(res["counts"]["changed"], 2)
        self.assertEqual(res["counts"]["retagged_stream_intact"], 2)
        for item in res["changed"]:
            self.assertEqual(item["detail_class"], "retagged_stream_intact")
            self.assertTrue(item["encoded_stream_equal"])
            self.assertNotEqual(
                item["baseline_full_sha256"], item["target_full_sha256"]
            )

    def test_candidate_same_head_tail_sample_different_payload_is_caught(self):
        # Create a 200 KiB .opus file (unsupported for encoded-stream range
        # parsing) where first 64 KiB and last 64 KiB stay identical, but
        # interior bytes differ: sample/duration is never proof, full SHA-256
        # catches the corruption, and encoded_stream stays 'unsupported'.
        opus = self.album / "02 - SampleTrap.opus"
        head = b"OggS" + b"\x11" * (65536 - 4)
        mid = b"\x22" * 65536
        tail = b"\x33" * 65536
        opus.write_bytes(head + mid + tail)

        baseline = build_manifest(str(self.root), quiet=True)
        opus_entry = next(
            e
            for e in baseline["entries"]
            if e["relpath"].endswith("02 - SampleTrap.opus")
        )
        self.assertEqual(opus_entry["encoded_stream"]["status"], "unsupported")
        self.assertIsNone(opus_entry["encoded_stream"]["digest"])

        # Alter only interior payload outside first/last 64 KiB samples.
        opus.write_bytes(head + (b"\x44" * 65536) + tail)
        current = build_manifest(str(self.root), quiet=True)
        res = compare_manifests(baseline, current)
        self.assertEqual(res["status"], "changed")
        self.assertEqual(res["counts"]["changed"], 1)
        self.assertEqual(res["changed"][0]["relpath"], opus_entry["relpath"])
        self.assertEqual(res["changed"][0]["detail_class"], "content_changed")

    def test_flac_streaminfo_md5_is_rfc9639_pcm_distinct_and_guards_malformed(self):
        # Real FLAC fixture carries STREAMINFO MD5 explicitly scoped to PCM.
        manifest = build_manifest(str(self.root), quiet=True)
        flac_entry = next(
            e for e in manifest["entries"] if e["relpath"].endswith("01 - Xtal.flac")
        )
        si = flac_entry["flac_streaminfo"]
        self.assertEqual(si["scope"], "decoded_pcm_rfc9639")
        self.assertEqual(si["algorithm"], "md5")
        self.assertEqual(si["status"], "present")
        self.assertNotEqual(si["digest"], flac_entry["full_file"]["digest"])

        # Zeroed STREAMINFO MD5 -> status 'unset' per RFC 9639.
        zero_flac = self.album / "02 - ZeroMD5.flac"
        raw = bytearray(self.flac.read_bytes())
        raw[26:42] = b"\x00" * 16
        zero_flac.write_bytes(bytes(raw))

        # Truncated/malformed FLAC -> guarded honestly as malformed/unverified.
        bad_flac = self.album / "03 - Broken.flac"
        bad_flac.write_bytes(b"fLaC\x00\x00\x00\x05short")

        m2 = build_manifest(str(self.root), quiet=True)
        by_rel = {e["relpath"]: e for e in m2["entries"]}
        z = by_rel["Aphex Twin/Selected Ambient Works/02 - ZeroMD5.flac"]
        self.assertEqual(z["flac_streaminfo"]["status"], "unset")
        self.assertIsNone(z["flac_streaminfo"]["digest"])

        b = by_rel["Aphex Twin/Selected Ambient Works/03 - Broken.flac"]
        self.assertEqual(b["flac_streaminfo"]["status"], "malformed")
        self.assertEqual(b["encoded_stream"]["status"], "unverified")

    def test_decoded_pcm_verified_and_unverified_decoder_paths(self):
        fake_ver = subprocess.CompletedProcess(
            ["ffmpeg", "-version"], 0, b"ffmpeg version 7.1.0-test\n", b""
        )

        # Clean decode records tool version and exact full_decoded_pcm digest.
        with (
            mock.patch.object(
                preservation.shutil, "which", return_value="/usr/bin/ffmpeg"
            ),
            mock.patch.object(preservation.subprocess, "run", return_value=fake_ver),
            mock.patch.object(
                preservation.subprocess,
                "Popen",
                side_effect=lambda *_a, **_k: _FakePopen(b"\x01\x02\x03\x04" * 16),
            ),
        ):
            baseline_pcm = build_manifest(str(self.root), decode_pcm=True, quiet=True)

        self.assertTrue(baseline_pcm["decoders"]["ffmpeg"]["available"])
        self.assertEqual(
            baseline_pcm["decoders"]["ffmpeg"]["version"], "ffmpeg version 7.1.0-test"
        )
        for e in baseline_pcm["entries"]:
            self.assertEqual(e["decoded_pcm"]["status"], "verified")
            self.assertEqual(e["decoded_pcm"]["coverage"], "full_decoded_pcm")
            self.assertEqual(
                e["decoded_pcm"]["tool_version"], "ffmpeg version 7.1.0-test"
            )
            self.assertEqual(
                e["decoded_pcm"]["digest"],
                hashlib.sha256(b"\x01\x02\x03\x04" * 16).hexdigest(),
            )

        # Missing decoder fails closed to unverified and triggers partial outcome
        # when compared against the decoded baseline.
        with mock.patch.object(preservation.shutil, "which", return_value=None):
            unverified = build_manifest(str(self.root), decode_pcm=True, quiet=True)
        for e in unverified["entries"]:
            self.assertEqual(e["decoded_pcm"]["status"], "unverified")
            self.assertIsNone(e["decoded_pcm"]["digest"])
        res_partial = compare_manifests(baseline_pcm, unverified)
        self.assertEqual(res_partial["status"], "partial")
        self.assertEqual(res_partial["counts"]["partial"], 2)

        # Decoder error stderr also stays unverified (never claims proof).
        with (
            mock.patch.object(
                preservation.shutil, "which", return_value="/usr/bin/ffmpeg"
            ),
            mock.patch.object(preservation.subprocess, "run", return_value=fake_ver),
            mock.patch.object(
                preservation.subprocess,
                "Popen",
                side_effect=lambda *_a, **_k: _FakePopen(
                    b"\x01\x02", b"Error decoding packet", rc=0
                ),
            ),
        ):
            bad_dec = build_manifest(str(self.root), decode_pcm=True, quiet=True)
        for e in bad_dec["entries"]:
            self.assertEqual(e["decoded_pcm"]["status"], "unverified")
            self.assertIn("Error decoding packet", e["decoded_pcm"]["reason"])

    def test_extras_missing_album_artifact_and_no_private_lyric_or_abs_path_export(
        self,
    ):
        cover = self.album / "cover.jpg"
        cue = self.album / "album.cue"
        rip_log = self.album / "rip.log"
        lrc = self.album / "01 - Xtal.lrc"
        notes = self.album / "booklet.pdf"
        cover.write_bytes(b"\xff\xd8\xff\xe0FAKEJPEG")
        cue.write_text('FILE "01 - Xtal.flac" WAVE\n', encoding="utf-8")
        rip_log.write_text("EAC extraction logfile\n", encoding="utf-8")
        lrc.write_text("[00:01.00] PRIVATE LYRIC DO NOT EXPORT\n", encoding="utf-8")
        notes.write_bytes(b"%PDF-1.4\n")

        manifest_file = self.td / "baseline.json"
        rc = run_manifest(
            str(self.root), str(manifest_file), include_extras=True, quiet=True
        )
        self.assertEqual(rc, 0)
        raw_text = manifest_file.read_text(encoding="utf-8")
        # Never leak private lyric text or absolute filesystem paths.
        self.assertNotIn("PRIVATE LYRIC DO NOT EXPORT", raw_text)
        self.assertNotIn(str(self.root), raw_text)
        self.assertNotIn(str(self.td), raw_text)

        doc = json.loads(raw_text)
        self.assertEqual(doc["schema"], MANIFEST_SCHEMA)
        self.assertEqual(doc["schema_version"], MANIFEST_SCHEMA_VERSION)
        roles = {
            os.path.basename(e["relpath"]): e["role"]
            for e in doc["entries"]
            if e["kind"] == "extra"
        }
        self.assertEqual(
            roles,
            {
                "cover.jpg": "artwork",
                "album.cue": "cue",
                "rip.log": "log",
                "01 - Xtal.lrc": "lyrics",
                "booklet.pdf": "extra",
            },
        )

        # Delete cover.jpg and verify: baseline is never auto-reset and missing
        # album artifact is caught even without re-passing --include-extras.
        baseline_bytes_before = manifest_file.read_bytes()
        cover.unlink()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_v = run_verify_manifest(
                str(self.root),
                str(manifest_file),
                json_mode=True,
                fail_on_findings=True,
                quiet=True,
            )
        self.assertEqual(rc_v, 1)
        payload = json.loads(buf.getvalue())["payload"]
        self.assertEqual(payload["status"], "missing")
        self.assertEqual(payload["counts"]["missing"], 1)
        self.assertEqual(
            payload["missing"][0]["relpath"],
            "Aphex Twin/Selected Ambient Works/cover.jpg",
        )
        # Baseline file is strictly read-only and never reset.
        self.assertEqual(manifest_file.read_bytes(), baseline_bytes_before)

    def test_relocated_root_verifies_cleanly(self):
        manifest_file = self.td / "baseline.json"
        self.assertEqual(
            run_manifest(str(self.root), str(manifest_file), quiet=True), 0
        )

        relocated = self.td / "Archive" / "RelocatedLibrary"
        shutil.copytree(self.root, relocated)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = run_verify_manifest(
                str(relocated),
                str(manifest_file),
                json_mode=True,
                fail_on_findings=True,
                quiet=True,
            )
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())["payload"]
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["findings"], 0)
        self.assertTrue(payload["bag_digest_match"])

    def test_incomplete_traversal_reports_unknown_not_missing_and_sanitizes_paths(self):
        baseline = build_manifest(str(self.root), quiet=True)

        # Simulate a real os.walk PermissionError on Cursive/Domestica: it
        # reports the dir to onerror and does NOT yield its children. The
        # baseline track under that unreadable dir must classify as unknown
        # (never falsely missing), with traversal_complete=False.
        real_walk = preservation.os.walk

        def walk_with_error(top, onerror=None, followlinks=False):
            if onerror is not None:
                err = PermissionError(13, "Permission denied", str(self.mp3_album))
                onerror(err)
            for dirpath, dirnames, filenames in real_walk(
                top, onerror=onerror, followlinks=followlinks
            ):
                if os.path.realpath(dirpath) == os.path.realpath(str(self.mp3_album)):
                    continue
                yield dirpath, dirnames, filenames

        with mock.patch.object(preservation.os, "walk", side_effect=walk_with_error):
            partial_scan = build_manifest(str(self.root), quiet=True)
        self.assertFalse(partial_scan["traversal"]["complete"])
        self.assertEqual(
            partial_scan["traversal"]["unreadable_dirs"], ["Cursive/Domestica"]
        )
        res_dir = compare_manifests(baseline, partial_scan)
        self.assertEqual(res_dir["status"], "unknown")
        self.assertFalse(res_dir["traversal_complete"])
        self.assertEqual(res_dir["counts"]["missing"], 0)
        self.assertEqual(res_dir["counts"]["unknown"], 1)
        self.assertEqual(
            res_dir["unknown"][0]["relpath"],
            "Cursive/Domestica/01 - The Casualty.mp3",
        )

        # Simulate an unreadable file during hashing -> unknown outcome AND
        # absolute host path must never leak into the serialized manifest JSON.
        real_hash = preservation._hash_full_and_encoded

        def fail_mp3(path, ext):
            if path.endswith(".mp3"):
                raise PermissionError(13, "Permission denied", path)
            return real_hash(path, ext)

        with mock.patch.object(
            preservation, "_hash_full_and_encoded", side_effect=fail_mp3
        ):
            unreadable_scan = build_manifest(str(self.root), quiet=True)
        self.assertNotIn(str(self.root), json.dumps(unreadable_scan))
        res_unknown = compare_manifests(baseline, unreadable_scan)
        self.assertEqual(res_unknown["status"], "unknown")
        self.assertEqual(res_unknown["counts"]["unknown"], 1)
        self.assertEqual(
            res_unknown["unknown"][0]["relpath"],
            "Cursive/Domestica/01 - The Casualty.mp3",
        )

    def test_unexpected_only_status_and_malformed_manifest_validation(self):
        baseline = build_manifest(str(self.root), quiet=True)
        extra_track = self.album / "02 - Added.flac"
        shutil.copy(FLAC_SRC, extra_track)
        current = build_manifest(str(self.root), quiet=True)
        res = compare_manifests(baseline, current)
        self.assertEqual(res["status"], "unexpected")
        self.assertEqual(res["counts"]["unexpected"], 1)
        self.assertEqual(res["counts"]["changed"], 0)

        # Malformed container types raise clean ValueError (exit 2), not AttributeError.
        bad_doc = dict(baseline)
        bad_doc["traversal"] = "not-a-dict"
        bad_path = self.td / "bad.json"
        bad_path.write_text(json.dumps(bad_doc), encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(
                run_verify_manifest(str(self.root), str(bad_path), quiet=True), 2
            )

    def test_replica_manifest_comparison_and_cli_surface(self):
        base_path = self.td / "base.json"
        rep_path = self.td / "replica.json"
        self.assertEqual(
            cli.main(
                ["--manifest", str(self.root), "--output", str(base_path), "--quiet"]
            ),
            0,
        )
        self.assertEqual(
            cli.main(
                ["--manifest", str(self.root), "--output", str(rep_path), "--quiet"]
            ),
            0,
        )

        # Identical independent replica manifests verify ok with no root needed.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(
                [
                    "--verifyManifest",
                    str(base_path),
                    "--replica",
                    str(rep_path),
                    "--json",
                    "--fail-on-findings",
                    "--quiet",
                ]
            )
        self.assertEqual(rc, 0)
        doc = json.loads(buf.getvalue())
        self.assertEqual(doc["mode"], "verify_manifest")
        self.assertIsInstance(doc["root"], list)
        self.assertEqual(doc["findings"], 0)
        self.assertEqual(doc["payload"]["status"], "ok")

        # Blank paths and --replica + --where refuse with exit 2.
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["--verifyManifest", ""]), 2)
            self.assertEqual(
                cli.main(["--verifyManifest", str(base_path), "--replica", ""]), 2
            )
            self.assertEqual(
                cli.main(
                    [
                        "--verifyManifest",
                        str(base_path),
                        "--replica",
                        str(rep_path),
                        "--where",
                        "rating >= 4",
                    ]
                ),
                2,
            )

    def test_interrupted_scan_exits_130_and_never_corrupts_output(self):
        out_file = self.td / "manifest.json"
        out_file.write_text('{"keep": "existing"}\n', encoding="utf-8")

        def boom(*_a, **_k):
            raise KeyboardInterrupt()

        with (
            mock.patch.object(preservation, "_hash_full_and_encoded", side_effect=boom),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = cli.main(
                ["--manifest", str(self.root), "--output", str(out_file), "--quiet"]
            )
        self.assertEqual(rc, 130)
        self.assertEqual(out_file.read_text(encoding="utf-8"), '{"keep": "existing"}\n')
        self.assertEqual(list(self.td.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
