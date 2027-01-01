"""Tests for interactive_menu's wiring through vir-tui 2.2.0's
interactive_session(): the session's published screen (utils.in_session)
selects the vir_tui progress box over captured tqdm output.
Also the cli/tui kwargs-parity pins: the house rule is that both faces
build the same kwargs and call the same modes/* functions directly, and
the c6575dc migration silently broke exactly that (the dead smart
playlist item, the dropped layout kwarg and toggles, the roots[0]
passthrough); these tests fail on any recurrence."""

import inspect

import vir_tui
import unittest
from pathlib import Path
from unittest import mock

from lattice import cli, tui, utils
from lattice.modes.artwork import run_art_mismatch_audit
from lattice.modes.audit import (
    run_album_consistency,
    run_junk_frame_audit,
    run_health_score,
    run_replaygain_audit,
    run_stray_audit,
    run_verify_replaygain,
)
from lattice.modes.ingest import run_ingest
from lattice.modes.integrity import (
    run_flac_mode,
    run_mp3_mode,
    run_opus_mode,
    run_wav_mode,
    run_wma_mode,
)
from lattice.modes.library import (
    diff_snapshot,
    write_ai_library,
    write_ai_wings,
    write_all_wings,
    write_export_db,
    write_music_library_tree,
    write_snapshot,
)
from lattice.modes.playlists import generate_playlist, run_check_playlists
from lattice.modes.preservation import run_manifest, run_verify_manifest
from lattice.modes.stats import run_stats


class _FakeSession:
    """Mimics the real lifecycle's screen ownership: a curses session
    publishes the screen into vir_tui while open, a text session leaves
    it None."""

    def __init__(self, screen):
        self.screen = screen
        self._saved = None

    def __enter__(self):
        if self.screen is not None:
            self._saved = vir_tui.menu._SCREEN
            vir_tui.menu._SCREEN = self.screen
        return self.screen

    def __exit__(self, *exc):
        if self.screen is not None:
            vir_tui.menu._SCREEN = self._saved
        return False


class InteractiveMenuWiringTests(unittest.TestCase):
    def _run_menu(self, screen):
        seen = {}

        def body():
            seen["in_session"] = utils.in_session()
            return 0

        with (
            mock.patch.object(
                tui, "interactive_session", return_value=_FakeSession(screen)
            ),
            mock.patch.object(tui, "_menu_session", side_effect=body),
        ):
            rc = tui.interactive_menu()
        return rc, seen

    def test_curses_session_selects_tui_progress_semantics(self):
        sentinel = object()
        rc, seen = self._run_menu(sentinel)
        self.assertEqual(rc, 0)
        self.assertTrue(seen["in_session"])
        self.assertFalse(utils.in_session())

    def test_no_curses_keeps_cli_progress_semantics(self):
        _rc, seen = self._run_menu(None)
        self.assertFalse(seen["in_session"])
        self.assertFalse(utils.in_session())

    def test_yes_at_extract_art_prompt_requests_dry_run(self):
        root = str(Path(__file__).parent / "fixtures" / "library")
        screen = mock.Mock()
        screen.getmaxyx.return_value = (24, 80)
        screen.get_wch.side_effect = ["y", "\n"]
        with (
            _FakeSession(screen),
            mock.patch.object(vir_tui.menu, "_USE_CURSES", True),
            mock.patch("curses.color_pair", return_value=0),
            mock.patch.object(tui, "get_library_roots", return_value=[root]),
            mock.patch.object(tui, "get_library_root", return_value=root),
            mock.patch.object(tui, "reset_terminal"),
            mock.patch.object(tui, "_select_main", side_effect=[(2, 0), tui._SEL_QUIT]),
            mock.patch.object(tui, "run_with_capture") as capture,
        ):
            self.assertEqual(tui._menu_session(), 0)

        capture.assert_called_once_with(
            "Extract cover art", tui.run_extract_art, [root], quiet=False, dry_run=True
        )


class _PromptScript:
    """Answers vir_tui prompts by substring, so each parity case states only
    the values it cares about. An unscripted prompt fails the test rather
    than silently taking a default."""

    def __init__(self, answers):
        self.answers = answers

    def __call__(self, prompt, *args, **kwargs):
        for needle, value in self.answers.items():
            if needle in prompt:
                return value
        raise AssertionError(f"unscripted prompt: {prompt!r}")


def _bound(fn, args, kwargs):
    """Bind a recorded call onto the real mode function's signature so
    positional/keyword shape differences between the faces cancel out."""
    sig = inspect.signature(fn)
    ba = sig.bind(*args, **kwargs)
    ba.apply_defaults()
    return dict(ba.arguments)


class CliTuiKwargsParityTests(unittest.TestCase):
    """Both faces must build the same kwargs for the same mode. Each case
    records the CLI dispatch call and the TUI run_with_capture call with the
    real modes patched out, binds both onto the mode's signature, and
    compares."""

    ROOTS = [str((Path(__file__).parent / "fixtures" / "library").resolve())]
    LAYOUT = "{artist}/{album}"
    OUT = "parity_out.txt"
    RULE = "rating >= 4"

    def _parity(
        self,
        *,
        mode,  # name of the mode function, identical in cli and tui namespaces
        real,  # the real function, for signature binding
        cli_argv,
        selections,  # scripted menu returns, ending with the exit choice
        answers,
        main_menu,  # True: entries in _menu_session; False: _library_submenu
    ):
        prompt = _PromptScript(answers)
        select = "_select_main" if main_menu else "_select_library"
        with (
            mock.patch.object(cli, mode, return_value=0) as cli_mode,
            mock.patch.object(tui, mode) as tui_mode,
            mock.patch.object(tui, "run_with_capture") as capture,
            mock.patch.object(tui, "reset_terminal"),
            mock.patch.object(tui, select, side_effect=list(selections)),
            mock.patch.object(tui, "get_library_roots", return_value=self.ROOTS),
            mock.patch.object(tui, "get_library_root", return_value=self.ROOTS[0]),
            mock.patch.object(tui, "get_layout", return_value=self.LAYOUT),
            mock.patch.object(tui, "ask", side_effect=prompt),
            mock.patch.object(tui, "ask_yn", side_effect=prompt),
            mock.patch.object(tui, "prompt_int", side_effect=prompt),
            mock.patch.object(tui, "prompt_out", side_effect=prompt),
        ):
            cli.main(cli_argv)
            if main_menu:
                tui._menu_session()
            else:
                tui._library_submenu(list(self.ROOTS))

        cli_args, cli_kwargs = cli_mode.call_args
        capture_args, capture_kwargs = capture.call_args
        _title, tui_func, *tui_args = capture_args
        tui_kwargs = dict(capture_kwargs)
        tui_kwargs.pop("footer", None)  # consumed by run_with_capture itself

        # The TUI must target the same mode function the CLI dispatches to.
        self.assertIs(tui_func, tui_mode)
        self.assertEqual(
            _bound(real, cli_args, cli_kwargs), _bound(real, tui_args, tui_kwargs)
        )

    def test_library_tree(self):
        self._parity(
            mode="write_music_library_tree",
            real=write_music_library_tree,
            cli_argv=[
                "--library",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--layout",
                self.LAYOUT,
            ],
            selections=[(0, 0), tui._SEL_LIB_BACK],
            answers={"Output file": self.OUT, "genres": False, "layout": self.LAYOUT},
            main_menu=False,
        )

    def test_library_tree_with_genres(self):
        # The --genres face and the TUI toggle must agree when on, too.
        self._parity(
            mode="write_music_library_tree",
            real=write_music_library_tree,
            cli_argv=[
                "--library",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--genres",
                "--layout",
                self.LAYOUT,
            ],
            selections=[(0, 0), tui._SEL_LIB_BACK],
            answers={"Output file": self.OUT, "genres": True, "layout": self.LAYOUT},
            main_menu=False,
        )

    def test_ai_library(self):
        self._parity(
            mode="write_ai_library",
            real=write_ai_library,
            cli_argv=[
                "--ai-library",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--layout",
                self.LAYOUT,
            ],
            selections=[(0, 1), tui._SEL_LIB_BACK],
            answers={"Output file": self.OUT, "layout": self.LAYOUT},
            main_menu=False,
        )

    def test_all_wings(self):
        self._parity(
            mode="write_all_wings",
            real=write_all_wings,
            cli_argv=[
                "--all-wings",
                "--root",
                self.ROOTS[0],
                "--output",
                "wings_parity",
                "--genres",
                "--paths",
                "--layout",
                self.LAYOUT,
            ],
            selections=[(0, 2), tui._SEL_LIB_BACK],
            answers={
                "Output directory": "wings_parity",
                "genres": True,
                "paths": True,
                "layout": self.LAYOUT,
            },
            main_menu=False,
        )

    def test_ai_wings(self):
        self._parity(
            mode="write_ai_wings",
            real=write_ai_wings,
            cli_argv=[
                "--ai-wings",
                "--root",
                self.ROOTS[0],
                "--output",
                "wings_ai_parity",
                "--layout",
                self.LAYOUT,
            ],
            selections=[(0, 3), tui._SEL_LIB_BACK],
            answers={
                "Output directory": "wings_ai_parity",
                "layout": self.LAYOUT,
            },
            main_menu=False,
        )

    def test_snapshot(self):
        self._parity(
            mode="write_snapshot",
            real=write_snapshot,
            cli_argv=["--snapshot", "--root", self.ROOTS[0], "--output", self.OUT],
            selections=[(0, 5), tui._SEL_LIB_BACK],
            answers={"Snapshot file": self.OUT},
            main_menu=False,
        )

    def test_diff_snapshot(self):
        self._parity(
            mode="diff_snapshot",
            real=diff_snapshot,
            cli_argv=[
                "--diff",
                "snap.tsv",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
            ],
            selections=[(0, 6), tui._SEL_LIB_BACK],
            answers={
                "Snapshot file to diff against": "snap.tsv",
                "Report file": self.OUT,
            },
            main_menu=False,
        )

    def test_export_db(self):
        self._parity(
            mode="write_export_db",
            real=write_export_db,
            cli_argv=[
                "--exportDb",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--layout",
                self.LAYOUT,
            ],
            selections=[(0, 7), tui._SEL_LIB_BACK],
            answers={"Database file": self.OUT},
            main_menu=False,
        )

    def test_preservation_manifest(self):
        self._parity(
            mode="run_manifest",
            real=run_manifest,
            cli_argv=[
                "--manifest",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--include-extras",
                "--decode-pcm",
                "--layout",
                self.LAYOUT,
            ],
            selections=[(0, 8), tui._SEL_LIB_BACK],
            answers={
                "Manifest file": self.OUT,
                "Include album extras": True,
                "decoded PCM": True,
            },
            main_menu=False,
        )

    def test_verify_preservation_manifest(self):
        self._parity(
            mode="run_verify_manifest",
            real=run_verify_manifest,
            cli_argv=[
                "--verifyManifest",
                "base.json",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--decode-pcm",
                "--verbose",
                "--layout",
                self.LAYOUT,
            ],
            selections=[(0, 9), tui._SEL_LIB_BACK],
            answers={
                "Baseline manifest": "base.json",
                "Report file": self.OUT,
                "Force-include": False,
                "decoded PCM": True,
                "empty sections": True,
            },
            main_menu=False,
        )

    def test_art_mismatch(self):
        self._parity(
            mode="run_art_mismatch_audit",
            real=run_art_mismatch_audit,
            cli_argv=[
                "--auditArtMismatch",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--verbose",
            ],
            selections=[(2, 3), tui._SEL_QUIT],
            answers={"Output file": self.OUT, "matched albums": True},
            main_menu=True,
        )

    def test_smart_playlist(self):
        # The regression: the menu item called generate_playlist without the
        # required rule and TypeError'd into the error pager on every run.
        self._parity(
            mode="generate_playlist",
            real=generate_playlist,
            cli_argv=[
                "--playlist",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--rule",
                self.RULE,
                "--layout",
                self.LAYOUT,
            ],
            selections=[(0, 4), tui._SEL_LIB_BACK],
            answers={
                "Output file": self.OUT,
                "rule": self.RULE,
                "layout": self.LAYOUT,
            },
            main_menu=False,
        )

    def test_flac_integrity(self):
        # The FLAC entry is parity-pinned too: prefer + the ffmpeg path (the
        # CLI's --ffmpeg never reached run_flac_mode before) + resume.
        self._parity(
            mode="run_flac_mode",
            real=run_flac_mode,
            cli_argv=[
                "--testFLAC",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--prefer",
                "ffmpeg",
                "--ffmpeg",
                "/usr/bin/ffmpeg",
            ],
            selections=[(1, 0), tui._SEL_QUIT],
            answers={
                "Output file": self.OUT,
                "Workers": 4,
                "Preferred tool": "ffmpeg",
                "ffmpeg path": "/usr/bin/ffmpeg",
                "Resume": False,
            },
            main_menu=True,
        )

    def test_stats(self):
        self._parity(
            mode="run_stats",
            real=run_stats,
            cli_argv=[
                "--stats",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--layout",
                self.LAYOUT,
            ],
            selections=[(0, 1), tui._SEL_QUIT],
            answers={"Output file": self.OUT, "layout": self.LAYOUT},
            main_menu=True,
        )

    def test_replaygain_audit(self):
        self._parity(
            mode="run_replaygain_audit",
            real=run_replaygain_audit,
            cli_argv=[
                "--auditReplayGain",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--verbose",
            ],
            selections=[(3, 5), tui._SEL_QUIT],
            answers={"Output file": self.OUT, "fully-tagged": True},
            main_menu=True,
        )

    def test_verify_replaygain(self):
        self._parity(
            mode="run_verify_replaygain",
            real=run_verify_replaygain,
            cli_argv=[
                "--verifyReplayGain",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--target-lufs",
                "-14",
                "--tolerance",
                "0.3",
                "--verbose",
            ],
            selections=[(3, 6), tui._SEL_QUIT],
            answers={
                "Output file": self.OUT,
                "Target loudness": -14,
                "Tolerance": "0.3",
                "fully-correct": True,
            },
            main_menu=True,
        )

    def test_album_consistency(self):
        self._parity(
            mode="run_album_consistency",
            real=run_album_consistency,
            cli_argv=[
                "--auditAlbums",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--verbose",
            ],
            selections=[(3, 8), tui._SEL_QUIT],
            answers={"Output file": self.OUT, "no findings": True},
            main_menu=True,
        )

    def test_stray_audit(self):
        self._parity(
            mode="run_stray_audit",
            real=run_stray_audit,
            cli_argv=[
                "--auditStrays",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--layout",
                self.LAYOUT,
            ],
            selections=[(3, 9), tui._SEL_QUIT],
            answers={"Output file": self.OUT, "layout": self.LAYOUT},
            main_menu=True,
        )

    def test_check_playlists(self):
        self._parity(
            mode="run_check_playlists",
            real=run_check_playlists,
            cli_argv=[
                "--checkPlaylists",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--verbose",
            ],
            selections=[(3, 7), tui._SEL_QUIT],
            answers={"Output file": self.OUT, "no problems": True},
            main_menu=True,
        )

    def test_junk_frames(self):
        self._parity(
            mode="run_junk_frame_audit",
            real=run_junk_frame_audit,
            cli_argv=[
                "--auditJunkFrames",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--verbose",
            ],
            selections=[(3, 3), tui._SEL_QUIT],
            answers={"Output file": self.OUT, "no findings": True},
            main_menu=True,
        )

    def test_health_score(self):
        self._parity(
            mode="run_health_score",
            real=run_health_score,
            cli_argv=[
                "--healthScore",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--verbose",
            ],
            selections=[(3, 10), tui._SEL_QUIT],
            answers={
                "Output file": self.OUT,
                "bitrate floor": 192,
                "resolution": 500,
                "perfect-score": True,
            },
            main_menu=True,
        )

    def test_mp3_integrity_takes_an_ffmpeg_path(self):
        # The decode modes always run through ffmpeg, so the TUI asks for
        # the path (blank = PATH), never a y/N tool choice: its True used
        # to reach Path() and TypeError on every "y" answer.
        self._parity(
            mode="run_mp3_mode",
            real=run_mp3_mode,
            cli_argv=[
                "--testMP3",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--ffmpeg",
                "/usr/bin/ffmpeg",
                "--only-errors",
            ],
            selections=[(1, 1), tui._SEL_QUIT],
            answers={
                "Output file": self.OUT,
                "Workers": 4,
                "ffmpeg path": "/usr/bin/ffmpeg",
                "List passing": False,
                "Resume": False,
            },
            main_menu=True,
        )

    def test_opus_integrity_takes_an_ffmpeg_path(self):
        self._parity(
            mode="run_opus_mode",
            real=run_opus_mode,
            cli_argv=[
                "--testOpus",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--ffmpeg",
                "/usr/bin/ffmpeg",
                "--only-errors",
            ],
            selections=[(1, 2), tui._SEL_QUIT],
            answers={
                "Output file": self.OUT,
                "Workers": 4,
                "ffmpeg path": "/usr/bin/ffmpeg",
                "List passing": False,
                "Resume": False,
            },
            main_menu=True,
        )

    def test_wav_integrity_takes_an_ffmpeg_path(self):
        self._parity(
            mode="run_wav_mode",
            real=run_wav_mode,
            cli_argv=[
                "--testWAV",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--ffmpeg",
                "/usr/bin/ffmpeg",
                "--only-errors",
            ],
            selections=[(1, 3), tui._SEL_QUIT],
            answers={
                "Output file": self.OUT,
                "Workers": 4,
                "ffmpeg path": "/usr/bin/ffmpeg",
                "List passing": False,
                "Resume": False,
            },
            main_menu=True,
        )

    def test_wma_integrity_takes_an_ffmpeg_path(self):
        self._parity(
            mode="run_wma_mode",
            real=run_wma_mode,
            cli_argv=[
                "--testWMA",
                "--root",
                self.ROOTS[0],
                "--output",
                self.OUT,
                "--ffmpeg",
                "/usr/bin/ffmpeg",
                "--only-errors",
            ],
            selections=[(1, 4), tui._SEL_QUIT],
            answers={
                "Output file": self.OUT,
                "Workers": 4,
                "ffmpeg path": "/usr/bin/ffmpeg",
                "List passing": False,
                "Resume": False,
            },
            main_menu=True,
        )

    def test_ingest_baseline_reaches_snapshot(self):
        # The TUI used to pass baseline= (the CLI flag name) to run_ingest,
        # which takes snapshot=: every interactive ingest run died with a
        # TypeError before the menu did anything.
        baseline = "/tmp/parity-snapshot.json"
        self._parity(
            mode="run_ingest",
            real=run_ingest,
            cli_argv=[
                "--ingest",
                self.ROOTS[0],
                "--apply",
                "--allow-new-genre",
                "--baseline",
                baseline,
            ],
            selections=[(4, 9), tui._SEL_QUIT],
            answers={
                "Allow creating": True,
                "Snapshot baseline": baseline,
                "APPLY the full ritual": True,
            },
            main_menu=True,
        )

    # NOTE: clean/apestrip/lyrics have no parity cases on purpose — the TUI
    # gate passes assume_yes=True where the CLI face keeps its own TTY
    # prompt, so the kwargs legitimately differ on that one flag. Their
    # wiring is pinned structurally in test_write_modes.py instead.


class RootPassthroughTests(unittest.TestCase):
    """The multi-root contract: a library_roots config reaches the modes as
    the full filtered list (as the CLI passes it), the title says how many,
    and the write modes refuse a multi-root config instead of silently
    picking the first tree."""

    ROOTS = ["/data/Music", "/mnt/usb/Albums"]

    def _session(self, roots, selection, existing=None):
        existing = set(roots) if existing is None else set(existing)
        notified = []
        with (
            mock.patch.object(tui, "get_library_roots", return_value=list(roots)),
            mock.patch.object(
                tui, "get_library_root", return_value=roots[0] if roots else None
            ),
            mock.patch.object(
                tui.os.path, "isdir", side_effect=lambda p: p in existing
            ),
            mock.patch.object(tui, "reset_terminal"),
            mock.patch.object(
                tui, "_select_main", side_effect=[selection, tui._SEL_QUIT]
            ) as sel,
            mock.patch.object(tui, "notify", side_effect=notified.append),
        ):
            rc = tui._menu_session()
        title = sel.call_args[0][0] if sel.call_args else None
        return rc, title, notified

    def test_title_counts_multiple_roots(self):
        rc, title, _notified = self._session(self.ROOTS, tui._SEL_QUIT)
        self.assertEqual(rc, 0)
        self.assertEqual(title, "lattice-music (2 roots)")

    def test_missing_root_stops_the_session(self):
        vanished = ["/gone/Music"]
        rc, _title, notified = self._session(vanished, tui._SEL_QUIT, existing=[])
        self.assertEqual(rc, 1)
        self.assertTrue(any("/gone/Music" in n for n in notified))

    def test_first_run_prompts_saves_and_continues(self):
        # Empty config + TTY: the TUI prompts (README promises both faces),
        # re-asks a typo, saves the validated directory, and continues in.
        good = str((Path(__file__).parent / "fixtures" / "library").resolve())
        saved = []
        notified = []
        with (
            mock.patch.object(tui, "get_library_roots", side_effect=[[], [good]]),
            mock.patch.object(tui, "get_library_root", return_value=good),
            mock.patch.object(tui.os.path, "isdir", side_effect=lambda p: p == good),
            mock.patch.object(tui, "set_library_root", side_effect=saved.append),
            mock.patch.object(tui, "ask", side_effect=["/nowhere/typo", good]),
            mock.patch.object(tui, "notify", side_effect=notified.append),
            mock.patch.object(tui, "reset_terminal"),
            mock.patch.object(tui, "_select_main", side_effect=[tui._SEL_QUIT]) as sel,
            mock.patch.object(tui.sys.stdin, "isatty", return_value=True),
        ):
            rc = tui._menu_session()
        self.assertEqual(rc, 0)
        self.assertEqual(saved, [good])
        self.assertTrue(any("Not a directory" in n for n in notified))
        self.assertTrue(any("saved" in n for n in notified))
        sel.assert_called_once()

    def test_first_run_blank_answer_stops_cleanly(self):
        notified = []
        with (
            mock.patch.object(tui, "get_library_roots", return_value=[]),
            mock.patch.object(tui, "ask", side_effect=[""]),
            mock.patch.object(tui, "notify", side_effect=notified.append),
            mock.patch.object(tui, "reset_terminal"),
            mock.patch.object(tui, "_select_main") as sel,
            mock.patch.object(tui.sys.stdin, "isatty", return_value=True),
        ):
            rc = tui._menu_session()
        self.assertEqual(rc, 1)
        sel.assert_not_called()

    def test_write_mode_refuses_multi_root(self):
        rc, _title, notified = self._session(self.ROOTS, (4, 0))
        self.assertEqual(rc, 0)
        self.assertTrue(any("exactly one library root" in n for n in notified))


class MenuCursorPersistenceTests(unittest.TestCase):
    """vir-tui 2.8.0 adoption (issue #62): preserve menu cursor position with
    default=last_choice across both menu loops and remove dead fallback checks."""

    ROOTS = [str((Path(__file__).parent / "fixtures" / "library").resolve())]

    def test_select_wrappers_forward_default_to_tui_select(self):
        with mock.patch.object(tui, "tui_select", return_value=None) as sel:
            tui._select_main("lattice-music", default=(3, 2))
            tui._select_library(default=(0, 4))
        self.assertEqual(sel.call_args_list[0].kwargs["default"], (3, 2))
        self.assertEqual(sel.call_args_list[1].kwargs["default"], (0, 4))

    def test_main_menu_persists_last_choice_across_runs(self):
        seen_defaults: list = []
        selections = iter([(0, 1), "invalid", tui._SEL_QUIT])

        def fake_select(_title, *, default=None):
            seen_defaults.append(default)
            return next(selections)

        with (
            mock.patch.object(tui, "get_library_roots", return_value=self.ROOTS),
            mock.patch.object(tui, "get_library_root", return_value=self.ROOTS[0]),
            mock.patch.object(tui, "get_layout", return_value="{artist}/{album}"),
            mock.patch.object(tui, "reset_terminal"),
            mock.patch.object(tui, "_select_main", side_effect=fake_select),
            mock.patch.object(tui, "ask", side_effect=["", "{artist}/{album}"]),
            mock.patch.object(tui, "run_with_capture"),
        ):
            rc = tui._menu_session()
        self.assertEqual(rc, 0)
        self.assertEqual(seen_defaults, [None, (0, 1), (0, 1)])

    def test_library_submenu_persists_last_choice_across_runs(self):
        seen_defaults: list = []
        selections = iter([(0, 1), "invalid", tui._SEL_LIB_BACK])

        def fake_select(*, default=None):
            seen_defaults.append(default)
            return next(selections)

        with (
            mock.patch.object(tui, "get_layout", return_value="{artist}/{album}"),
            mock.patch.object(tui, "reset_terminal"),
            mock.patch.object(tui, "_select_library", side_effect=fake_select),
            mock.patch.object(tui, "prompt_out", return_value="ai.txt"),
            mock.patch.object(tui, "run_with_capture"),
        ):
            tui._library_submenu(list(self.ROOTS))
        self.assertEqual(seen_defaults, [None, (0, 1), (0, 1)])

    def test_tui_source_has_no_dead_fallback_checks(self):
        src = Path(tui.__file__).read_text(encoding="utf-8")
        self.assertNotIn('== "fallback"', src)


if __name__ == "__main__":
    unittest.main()
