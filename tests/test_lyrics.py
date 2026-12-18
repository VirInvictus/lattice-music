"""Tests for the lyrics write mode: the mode brain (test_lyrics.py) via an
injected fake LRCLIB fetcher — the suite's first network-seam stub — plus the
stray-audit pin that keeps --auditStrays from flagging our own sidecars."""

import contextlib
import http.client
import io
import json
import shutil
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from mutagen.id3 import ID3, TALB, TIT2, TPE1

from lattice import cli
from lattice.modes import lyrics
from lattice.modes.audit import SIDECAR_IGNORE_EXT
from lattice.modes.lyrics import run_lyrics
from lattice.tags import get_all_tags

FIXTURES = Path(__file__).parent / "fixtures" / "library"
MP3_SRC = FIXTURES / "Cursive" / "Domestica" / "01 - The Casualty.mp3"

SYNCED = "[00:12.00]first line\n[00:20.50]second line\n"


def _exact(synced=SYNCED, instrumental=False):
    """An LRCLIB /api/get-shaped record."""
    return {
        "instrumental": instrumental,
        "plainLyrics": "first line\nsecond line",
        "syncedLyrics": synced,
    }


def _fake_fetch(exact=None, search=None, calls=None):
    """A stand-in for lyrics._fetch_json: /api/get answers `exact` (None =
    the endpoint's 404 no-match), /api/search answers the `search` list.
    Appends every URL to `calls` when given."""

    def fetch(url):
        if calls is not None:
            calls.append(url)
        if "/api/get" in url:
            if exact is None:
                raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
            return exact
        if "/api/search" in url:
            return list(search or [])
        raise AssertionError(f"unexpected url: {url}")

    return fetch


def _tagged_mp3(path, artist="Cursive", title="The Casualty", album="Domestica"):
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(MP3_SRC, path)
    id3 = ID3(str(path))
    id3.setall("TIT2", [TIT2(encoding=3, text=[title])])
    id3.setall("TPE1", [TPE1(encoding=3, text=[artist])])
    id3.setall("TALB", [TALB(encoding=3, text=[album])])
    id3.save(str(path))


def _untagged_mp3(path):
    shutil.copy(MP3_SRC, path)
    ID3(str(path)).delete(str(path), delete_v1=True, delete_v2=True)


def _duration(path):
    return get_all_tags(str(path)).duration_s


class _Run:
    """run_lyrics with stdout captured and a fake fetcher wired in."""

    def __init__(self, fetch, tmp):
        self.fetch = fetch
        self.tmp = tmp
        self.out = io.StringIO()

    def __call__(self, *args, **kwargs):
        kwargs.setdefault("assume_yes", True)  # non-TTY convention anyway
        kwargs.setdefault("sleep_s", 0)
        with contextlib.redirect_stdout(self.out):
            return run_lyrics(str(self.tmp), *args, fetch=self.fetch, **kwargs)


class LyricsModeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.track = self.root / "Album" / "01 - The Casualty.mp3"
        _tagged_mp3(self.track)
        self.sidecar = self.root / "Album" / "01 - The Casualty.lrc"

    def tearDown(self):
        self._tmp.cleanup()

    def test_apply_writes_sidecar_and_logs(self):
        run = _Run(_fake_fetch(exact=_exact()), self.root)
        rc = run(dry_run=False)
        self.assertEqual(rc, 0)
        self.assertEqual(self.sidecar.read_text(encoding="utf-8"), SYNCED)
        log = (self.root / "lyrics.log").read_text(encoding="utf-8")
        self.assertIn("wrote 01 - The Casualty.lrc (LRCLIB)", log)
        self.assertIn("-> wrote 1 sidecar(s); 0 write error(s).", log)

    def test_dry_run_looks_up_but_writes_nothing(self):
        calls = []
        run = _Run(_fake_fetch(exact=_exact(), calls=calls), self.root)
        rc = run()  # dry-run is the default
        self.assertEqual(rc, 0)
        self.assertFalse(self.sidecar.exists())
        self.assertFalse((self.root / "lyrics.log").exists())
        # The lookup pass really ran: one exact-hit request, and the preview's
        # hit count is a real count, not a guess.
        self.assertEqual(len(calls), 1)
        self.assertIn("1 match(es)", run.out.getvalue())
        self.assertIn("Dry run: no files modified.", run.out.getvalue())

    def test_skip_existing(self):
        self.sidecar.write_text("keep me\n", encoding="utf-8")
        calls = []
        run = _Run(_fake_fetch(exact=_exact(), calls=calls), self.root)
        rc = run(dry_run=False)
        self.assertEqual(rc, 0)
        self.assertEqual(self.sidecar.read_text(encoding="utf-8"), "keep me\n")
        self.assertEqual(calls, [])  # skip happens before any LRCLIB request
        self.assertIn("1 already sided", run.out.getvalue())

    def test_force_overwrites(self):
        self.sidecar.write_text("stale\n", encoding="utf-8")
        run = _Run(_fake_fetch(exact=_exact()), self.root)
        rc = run(dry_run=False, force=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.sidecar.read_text(encoding="utf-8"), SYNCED)

    def test_instrumental_is_reported_not_written(self):
        run = _Run(_fake_fetch(exact=_exact(instrumental=True)), self.root)
        rc = run(dry_run=False)
        self.assertEqual(rc, 0)
        self.assertFalse(self.sidecar.exists())
        self.assertIn("[inst]", run.out.getvalue())

    def test_plain_only_is_reported_not_written(self):
        run = _Run(_fake_fetch(exact=_exact(synced="")), self.root)
        rc = run(dry_run=False)
        self.assertEqual(rc, 0)
        self.assertFalse(self.sidecar.exists())
        self.assertIn("[plain]", run.out.getvalue())

    def test_not_found_is_reported(self):
        run = _Run(_fake_fetch(exact=None, search=[]), self.root)
        rc = run(dry_run=False)
        self.assertEqual(rc, 0)
        self.assertFalse(self.sidecar.exists())
        self.assertIn("[miss]", run.out.getvalue())
        self.assertIn("Nothing to write.", run.out.getvalue())

    def test_search_fallback_prefers_closest_duration(self):
        dur = _duration(self.track)
        far = _exact(synced="[00:01.00]far\n")
        far["duration"] = dur - 10
        near = _exact(synced="[00:01.00]near\n")
        near["duration"] = dur + 0.4
        run = _Run(_fake_fetch(exact=None, search=[far, near]), self.root)
        rc = run(dry_run=False)
        self.assertEqual(rc, 0)
        self.assertEqual(self.sidecar.read_text(encoding="utf-8"), "[00:01.00]near\n")

    def test_network_error_is_isolated_per_file(self):
        other = self.root / "Album" / "02 - Boom.mp3"
        _tagged_mp3(other, title="Boom")

        def fetch(url):
            if "track_name=Boom" in url:
                raise urllib.error.URLError("connection refused")
            return _exact()

        run = _Run(fetch, self.root)
        rc = run(dry_run=False)
        self.assertEqual(rc, 1)  # a hard error fails the run
        self.assertTrue(self.sidecar.exists())  # the healthy file still wrote
        self.assertIn("connection refused", run.out.getvalue())

    def test_incomplete_response_retries_and_other_tracks_still_write(self):
        healthy = self.root / "Album" / "02 - Healthy.mp3"
        _tagged_mp3(healthy, title="Healthy")
        truncated = mock.Mock()
        truncated.read.side_effect = http.client.IncompleteRead(b"partial", 30)
        complete = mock.Mock()
        complete.read.return_value = json.dumps(_exact()).encode()
        responses = [contextlib.nullcontext(truncated)] * 3
        responses.append(contextlib.nullcontext(complete))
        with (
            mock.patch.object(lyrics.urllib.request, "urlopen", side_effect=responses),
            mock.patch.object(lyrics.time, "sleep"),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            rc = run_lyrics(self.root, dry_run=False, sleep_s=0, assume_yes=True)
        self.assertEqual(rc, 1)
        self.assertEqual(truncated.read.call_count, 3)
        self.assertIn("IncompleteRead", out.getvalue())
        self.assertFalse(self.sidecar.exists())
        self.assertEqual(healthy.with_suffix(".lrc").read_text(), SYNCED)

    def test_untagged_file_skips_the_network(self):
        untagged = self.root / "Album" / "03 - Untagged.mp3"
        _untagged_mp3(untagged)
        calls = []
        run = _Run(_fake_fetch(exact=_exact(), calls=calls), self.root)
        rc = run(dry_run=False)
        self.assertEqual(rc, 0)
        self.assertFalse((self.root / "Album" / "03 - Untagged.lrc").exists())
        self.assertTrue(all("Untagged" not in c for c in calls))
        self.assertIn("[untagged]", run.out.getvalue())

    def test_sleep_paces_between_lookups_only(self):
        extra = self.root / "Album" / "02 - The Recluse.mp3"
        _tagged_mp3(extra, title="The Recluse")
        with mock.patch("lattice.modes.lyrics.time.sleep") as sleep:
            run = _Run(_fake_fetch(exact=_exact()), self.root)
            rc = run(sleep_s=0.25)
        self.assertEqual(rc, 0)
        self.assertEqual(
            sleep.call_args_list, [mock.call(0.25)]
        )  # between the two lookups, never after the last one

    def test_existing_sidecar_member_of_audit_ignore_set(self):
        # Cross-mode contract: --auditStrays must not flag the sidecars this
        # mode writes as import junk.
        self.assertIn(".lrc", SIDECAR_IGNORE_EXT)


class FetchRetryTests(unittest.TestCase):
    """The fetcher retries transient 429/5xx/connection failures with
    backoff (LRCLIB threw real Service Unavailables during the first master
    bake) and never retries a 404 — that is a no-match, not a failure."""

    class _FakeResp:
        def __init__(self, body):
            self._body = body

        def read(self):
            return self._body.encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def test_retries_503_then_succeeds(self):
        body = json.dumps({"syncedLyrics": "[00:01.00]hi"})
        responses = [
            urllib.error.HTTPError("u", 503, "Service Unavailable", None, None),
            self._FakeResp(body),
        ]
        with (
            mock.patch("lattice.modes.lyrics.time.sleep"),
            mock.patch(
                "lattice.modes.lyrics.urllib.request.urlopen",
                side_effect=responses,
            ),
        ):
            self.assertEqual(
                lyrics._fetch_json("https://lrclib.net/api/get?x=1"),
                {"syncedLyrics": "[00:01.00]hi"},
            )

    def test_404_propagates_without_retry(self):
        boom = urllib.error.HTTPError("u", 404, "Not Found", None, None)
        with (
            mock.patch("lattice.modes.lyrics.time.sleep") as snooze,
            mock.patch(
                "lattice.modes.lyrics.urllib.request.urlopen", side_effect=boom
            ) as urlopen,
        ):
            with self.assertRaises(urllib.error.HTTPError):
                lyrics._fetch_json("https://lrclib.net/api/get?x=1")
        self.assertEqual(urlopen.call_count, 1)
        self.assertFalse(snooze.called)

    def test_gives_up_after_three_attempts(self):
        boom = urllib.error.HTTPError("u", 503, "Service Unavailable", None, None)
        with (
            mock.patch("lattice.modes.lyrics.time.sleep"),
            mock.patch(
                "lattice.modes.lyrics.urllib.request.urlopen", side_effect=boom
            ) as urlopen,
        ):
            with self.assertRaises(urllib.error.HTTPError):
                lyrics._fetch_json("https://lrclib.net/api/get?x=1")
        self.assertEqual(urlopen.call_count, 3)


class LyricsDispatchTests(unittest.TestCase):
    """The package-surface contract: dry-run default, --apply opts in, the
    multi-root guard fires, and the mode flag stays mutually exclusive."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        # Non-TTY stdin (the write pass's confirm gate must not block
        # discover on a TTY) and an isolated config.json (cli.main resolves
        # the layout from the host config).
        not_tty = mock.patch.object(sys.stdin, "isatty", return_value=False)
        not_tty.start()
        self.addCleanup(not_tty.stop)
        cfg = mock.patch(
            "lattice.config.CONFIG_FILE", str(self.root / "missing-config.json")
        )
        cfg.start()
        self.addCleanup(cfg.stop)
        self.track = self.root / "t.mp3"
        _tagged_mp3(self.track)

    def tearDown(self):
        self._tmp.cleanup()

    def _main(self, argv):
        # The dispatch surface resolves the fetcher at call time, so patch it
        # here: without this, every dispatch test is a live LRCLIB request and
        # a 503 on their side fails the suite (the 2026-10-12 CI lesson).
        buf = io.StringIO()
        with (
            contextlib.redirect_stdout(buf),
            mock.patch("lattice.modes.lyrics._fetch_json", _fake_fetch(_exact())),
        ):
            return cli.main(argv)

    def test_dry_run_is_the_default(self):
        rc = self._main(["--lyrics", str(self.root), "--lyrics-sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertFalse((self.root / "t.lrc").exists())
        self.assertFalse((self.root / "lyrics.log").exists())

    def test_apply_writes_and_logs(self):
        rc = self._main(["--lyrics", str(self.root), "--apply", "--lyrics-sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertTrue((self.root / "t.lrc").exists())
        log = (self.root / "lyrics.log").read_text(encoding="utf-8")
        self.assertIn("wrote t.lrc (LRCLIB)", log)

    def test_dry_run_flag_beats_apply(self):
        rc = self._main(
            ["--lyrics", str(self.root), "--apply", "--dry-run", "--lyrics-sleep", "0"]
        )
        self.assertEqual(rc, 0)
        self.assertFalse((self.root / "t.lrc").exists())
        self.assertFalse((self.root / "lyrics.log").exists())

    def test_multiple_roots_are_rejected(self):
        other = Path(self._tmp.name) / "Other"
        other.mkdir()
        rc = self._main(
            [
                "--lyrics",
                "--root",
                str(self.root),
                "--root",
                str(other),
                "--apply",
                "--lyrics-sleep",
                "0",
            ]
        )
        self.assertEqual(rc, 2)
        self.assertFalse((self.root / "t.lrc").exists())

    def test_mode_flags_are_mutually_exclusive(self):
        with self.assertRaises(SystemExit):
            self._main(["--lyrics", "--apestrip", str(self.root)])


class LyricsQuietAndPacingTests(unittest.TestCase):
    """The v6.6.2 pacing fix: the rate-limit sleep rides real LRCLIB traffic
    only (an already-sided track made no request; an untagged file returns
    before the fetch), the progress bar routes through _make_pbar, and
    quiet=True silences every stdout and stderr line."""

    def test_no_sleep_for_already_sided_or_untagged(self):
        with tempfile.TemporaryDirectory() as td:
            for i in range(3):
                _tagged_mp3(Path(td) / f"s{i}.mp3")
                (Path(td) / f"s{i}.lrc").write_text("[00:01.00] hi\n", encoding="utf-8")
            _untagged_mp3(Path(td) / "u.mp3")
            sleeps: list[float] = []
            with mock.patch.object(
                lyrics.time, "sleep", side_effect=lambda s: sleeps.append(s)
            ):
                rc = run_lyrics(
                    td, dry_run=True, sleep_s=0.5, quiet=True, fetch=_fake_fetch(None)
                )
            self.assertEqual(rc, 0)
            self.assertEqual(sleeps, [])

    def test_quiet_prints_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            _untagged_mp3(Path(td) / "u.mp3")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = run_lyrics(
                    td, dry_run=True, sleep_s=0.5, quiet=True, fetch=_fake_fetch(None)
                )
            self.assertEqual(rc, 0)
            self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_quiet_apply_still_writes_lyrics_and_log(self):
        with tempfile.TemporaryDirectory() as td:
            track = Path(td) / "song.mp3"
            _tagged_mp3(track)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                rc = run_lyrics(
                    td,
                    dry_run=False,
                    quiet=True,
                    assume_yes=True,
                    fetch=_fake_fetch(exact=_exact()),
                )
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(track.with_suffix(".lrc").read_text(), SYNCED)
            self.assertIn("wrote song.lrc", (Path(td) / "lyrics.log").read_text())

    def test_sleep_paces_real_lookups(self):
        with tempfile.TemporaryDirectory() as td:
            _untagged_mp3(Path(td) / "a.mp3")  # first: no fetch, no sleep
            for name in ("b.mp3", "c.mp3"):
                _tagged_mp3(Path(td) / name)
            sleeps: list[float] = []
            with mock.patch.object(
                lyrics.time, "sleep", side_effect=lambda s: sleeps.append(s)
            ):
                rc = run_lyrics(
                    td,
                    dry_run=True,
                    sleep_s=0.5,
                    quiet=True,
                    fetch=_fake_fetch(exact=_exact()),
                )
            self.assertEqual(rc, 0)
            # After b only: a is untagged, c is the last file.
            self.assertEqual(sleeps, [0.5])


class LyricsResilienceTests(unittest.TestCase):
    """The v6.11.0 resilience: a plain-only exact hit falls back to search,
    a normalized query retry covers remasters and featured artists, a
    mis-timed synced candidate is rejected, and a numeric Retry-After
    header paces the retries."""

    def test_final_timestamp_rejects_an_overtimed_candidate(self):
        from lattice.modes.lyrics import _final_timestamp, _pick_search

        long_lrc = "[00:01.0] a\n[09:59.0] b"
        good_lrc = "[00:01.0] a\n[02:59.0] b"
        results = [
            {"syncedLyrics": long_lrc, "duration": 599},
            {"syncedLyrics": good_lrc, "duration": 179},
        ]
        picked = _pick_search(results, 180.0, "A", "T")
        self.assertEqual(picked["syncedLyrics"], good_lrc)
        self.assertEqual(_final_timestamp(good_lrc), 179.0)

    def test_normalized_query_strips_brackets_and_feat(self):
        from lattice.modes.lyrics import _normalized_query

        self.assertEqual(
            _normalized_query("Artist A feat. Artist B", "Song (2011 Remaster)"),
            ("Artist A", "Song"),
        )
        self.assertEqual(_normalized_query("A / B", "Song [Live]"), ("A", "Song"))

    def test_retry_after_header_is_honored(self):

        from lattice.modes import lyrics

        waits: list[float] = []

        def fake_sleep(s):
            waits.append(s)

        err = urllib.error.HTTPError(
            "url", 429, "slow down", {"Retry-After": "7"}, io.BytesIO(b"")
        )
        with (
            mock.patch.object(
                lyrics.urllib.request,
                "urlopen",
                side_effect=err,
            ),
            mock.patch.object(lyrics.time, "sleep", side_effect=fake_sleep),
        ):
            with self.assertRaises(urllib.error.HTTPError):
                lyrics._fetch_json("https://example.invalid/api")
        self.assertEqual(waits, [7.0, 7.0])


if __name__ == "__main__":
    unittest.main()
