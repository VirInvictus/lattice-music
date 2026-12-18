import contextlib
import io
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path

from lattice.modes.playlists import (
    _evaluate_rule,
    check_playlist,
    run_check_playlists,
    validate_rule,
)

# Only the fields _evaluate_rule reads.
FakeTag = namedtuple(
    "FakeTag", "rating genre artist album title duration_s bitrate_kbps year trackno"
)


def tag(**kw):
    base = {
        "rating": None,
        "genre": None,
        "artist": None,
        "album": None,
        "title": None,
        "duration_s": None,
        "bitrate_kbps": None,
        "year": None,
        "trackno": None,
    }
    base.update(kw)
    return FakeTag(**base)


class ValidateRuleTests(unittest.TestCase):
    """T6g: a rule that can never evaluate is one error before the walk, not
    one stderr line per track (the TUI paged thousands of identical lines)."""

    def test_valid_rules_pass(self):
        for rule in ("", "rating >= 4", "rating >= 4 AND genre == 'Jazz'"):
            self.assertIsNone(validate_rule(rule), rule)

    def test_syntax_error_is_reported(self):
        self.assertIsNotNone(validate_rule("rating >="))

    def test_unknown_field_is_reported(self):
        err = validate_rule("stars >= 4")
        self.assertIsNotNone(err)
        self.assertIn("stars", err)

    def test_disallowed_construct_is_reported(self):
        self.assertIsNotNone(validate_rule("__import__('os')"))

    def test_division_by_numeric_field_is_valid(self):
        # The dummy metadata is all zeros; dividing by a field is a
        # data-dependent outcome, not a structural error, and real tracks
        # never carry duration/bitrate 0.
        self.assertIsNone(validate_rule("bitrate / duration > 200"))


class RuleEvalTests(unittest.TestCase):
    def test_empty_rule_matches_everything(self):
        self.assertTrue(_evaluate_rule("", tag(), {}))
        self.assertTrue(_evaluate_rule("   ", tag(), {}))

    def test_numeric_comparison(self):
        self.assertTrue(_evaluate_rule("rating >= 4", tag(rating=5.0), {}))
        self.assertFalse(_evaluate_rule("rating >= 4", tag(rating=3.0), {}))

    def test_string_equality_and_membership(self):
        self.assertTrue(_evaluate_rule("genre == 'Jazz'", tag(genre="Jazz"), {}))
        self.assertTrue(_evaluate_rule("'azz' in genre", tag(genre="Jazz"), {}))
        self.assertFalse(_evaluate_rule("genre == 'Rock'", tag(genre="Jazz"), {}))

    def test_boolean_and_or(self):
        t = tag(rating=5.0, genre="Jazz")
        self.assertTrue(_evaluate_rule("rating >= 4 and genre == 'Jazz'", t, {}))
        self.assertFalse(_evaluate_rule("rating >= 4 and genre == 'Rock'", t, {}))
        self.assertTrue(_evaluate_rule("rating < 2 or genre == 'Jazz'", t, {}))

    def test_sql_style_and_or_convenience(self):
        t = tag(rating=5.0, genre="Jazz")
        self.assertTrue(_evaluate_rule("rating >= 4 AND genre == 'Jazz'", t, {}))
        self.assertTrue(_evaluate_rule("rating < 2 OR genre == 'Jazz'", t, {}))

    def test_sql_keywords_inside_string_literals_survive(self):
        # The old str.replace rewrote ' AND ' inside quoted strings too, so
        # this genre could never match.
        t = tag(genre="Drum AND Bass")
        self.assertTrue(_evaluate_rule("genre == 'Drum AND Bass'", t, {}))
        self.assertTrue(_evaluate_rule('genre == "Drum AND Bass"', t, {}))
        t2 = tag(rating=5.0, genre="Drum AND Bass")
        self.assertTrue(
            _evaluate_rule("rating >= 4 AND genre == 'Drum AND Bass'", t2, {})
        )
        self.assertFalse(
            _evaluate_rule("rating < 2 AND genre == 'Drum AND Bass'", t2, {})
        )

    def test_sql_keywords_without_surrounding_spaces(self):
        # Word-bounded matching folds AND/OR even without padding spaces.
        t = tag(rating=5.0, genre="Jazz")
        self.assertTrue(_evaluate_rule("(rating >= 4)AND(genre == 'Jazz')", t, {}))

    def test_chained_comparison(self):
        self.assertTrue(_evaluate_rule("2 <= rating <= 4", tag(rating=3.0), {}))
        self.assertFalse(_evaluate_rule("2 <= rating <= 4", tag(rating=5.0), {}))

    def test_layout_fallback_fields(self):
        self.assertTrue(
            _evaluate_rule("artist == 'Aphex Twin'", tag(), {"artist": "Aphex Twin"})
        )

    # --- security: the old eval() sandbox was escapable; these must NOT run ---

    def test_attribute_access_is_rejected(self):
        # The classic sandbox escape; must be refused, not executed.
        self.assertFalse(
            _evaluate_rule("genre.__class__.__mro__[-1]", tag(genre="x"), {})
        )

    def test_dunder_and_calls_are_rejected(self):
        self.assertFalse(_evaluate_rule("__import__('os')", tag(), {}))
        self.assertFalse(_evaluate_rule("open('/etc/passwd')", tag(), {}))

    def test_unknown_field_is_rejected(self):
        self.assertFalse(_evaluate_rule("bogus == 1", tag(), {}))

    def test_subscript_is_rejected(self):
        self.assertFalse(_evaluate_rule("genre[0] == 'J'", tag(genre="Jazz"), {}))


class CheckPlaylistTests(unittest.TestCase):
    def _pl(self, td: str, name: str = "mix.m3u", lines: list[str] = ()) -> Path:
        p = Path(td) / name
        p.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        return p

    def test_clean_absolute_playlist(self):
        with tempfile.TemporaryDirectory() as td:
            track = Path(td) / "01.flac"
            track.write_bytes(b"")
            pl = self._pl(
                td, lines=["#EXTM3U", "#EXTINF:120,Artist - Title", str(track)]
            )
            has_header, entries, missing, missing_rows = check_playlist(pl)
            self.assertTrue(has_header)
            self.assertEqual((entries, missing, missing_rows), (1, 0, []))

    def test_missing_targets_are_listed_with_line_numbers(self):
        with tempfile.TemporaryDirectory() as td:
            pl = self._pl(
                td,
                lines=[
                    "#EXTM3U",
                    str(Path(td) / "gone.flac"),
                    str(Path(td) / "also-gone.flac"),
                ],
            )
            has_header, entries, missing, rows = check_playlist(pl)
            self.assertEqual((has_header, entries, missing), (True, 2, 2))
            self.assertEqual([r[0] for r in rows], [2, 3])

    def test_missing_extm3u_header_is_flagged(self):
        with tempfile.TemporaryDirectory() as td:
            track = Path(td) / "01.flac"
            track.write_bytes(b"")
            pl = self._pl(td, lines=[str(track)])
            has_header, entries, missing, _rows = check_playlist(pl)
            self.assertFalse(has_header)
            self.assertEqual((entries, missing), (1, 0))

    def test_relative_entries_resolve_against_the_playlist(self):
        with tempfile.TemporaryDirectory() as td:
            sub = Path(td) / "playlists"
            sub.mkdir()
            track = Path(td) / "Album" / "01.flac"
            track.parent.mkdir()
            track.write_bytes(b"")
            pl = sub / "rel.m3u"
            pl.write_text("../Album/01.flac\n", encoding="utf-8")
            _h, entries, missing, _rows = check_playlist(pl)
            self.assertEqual((entries, missing), (1, 0))

    def test_empty_playlist(self):
        with tempfile.TemporaryDirectory() as td:
            pl = self._pl(td, lines=["#EXTM3U"])
            has_header, entries, missing, _rows = check_playlist(pl)
            self.assertTrue(has_header)
            self.assertEqual((entries, missing), (0, 0))

    def test_utf8_bom_playlist_parses(self):
        # foobar2000 on Windows writes .m3u8 with a BOM; utf-8-sig strips it
        # so the header detects and the BOM'd line is not a phantom track.
        with tempfile.TemporaryDirectory() as td:
            track = Path(td) / "01.flac"
            track.write_bytes(b"")
            pl = Path(td) / "bom.m3u8"
            pl.write_bytes(b"\xef\xbb\xbf#EXTM3U\n" + str(track).encode() + b"\n")
            has_header, entries, missing, rows = check_playlist(pl)
            self.assertTrue(has_header)
            self.assertEqual((entries, missing), (1, 0))
            self.assertEqual(rows, [])


class RunCheckPlaylistsTests(unittest.TestCase):
    def test_report_and_verbose(self):
        with tempfile.TemporaryDirectory() as td:
            gone = Path(td) / "Album" / "01.flac"
            gone.parent.mkdir()
            gone.write_bytes(b"")
            live = Path(td) / "Album" / "02.flac"
            live.write_bytes(b"")
            (Path(td) / "good.m3u").write_text(f"#EXTM3U\n{live}\n", encoding="utf-8")
            (Path(td) / "stale.m3u").write_text(
                f"#EXTM3U\n{gone}\n{Path(td) / 'vanished.flac'}\n",
                encoding="utf-8",
            )
            out = Path(td) / "check.txt"
            rc = run_check_playlists([td], str(out), quiet=True)
            self.assertEqual(rc, 0)
            report = out.read_text(encoding="utf-8")
            self.assertIn("PLAYLIST CHECK REPORT", report)
            self.assertIn("stale.m3u (1 of 2 missing)", report)
            self.assertIn("vanished.flac", report)
            self.assertNotIn("good.m3u", report)

            out_v = Path(td) / "check_v.txt"
            run_check_playlists([td], str(out_v), verbose=True, quiet=True)
            self.assertIn("CLEAN (1)", out_v.read_text(encoding="utf-8"))
            self.assertIn("good.m3u", out_v.read_text(encoding="utf-8"))

    def test_no_playlists_found(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "check.txt"
            rc = run_check_playlists([td], str(out), quiet=True)
            self.assertEqual(rc, 0)
            self.assertIn("No .m3u", out.read_text(encoding="utf-8"))


class ValidateStructureTests(unittest.TestCase):
    """The v6.8.10 structural pass: the dummy-value evaluation short-circuits
    and/or, so an invalid field behind a false left branch used to validate
    clean and fail per track during the walk."""

    def test_invalid_field_behind_and_is_refused(self):
        # duration > 0 is False on the dummy values, so the old evaluation
        # never reached bogus_field and returned None.
        err = validate_rule("duration > 0 and bogus_field == 1")
        self.assertIsNotNone(err)
        self.assertIn("bogus_field", err)

    def test_compile_where_refuses_the_same_rule(self):
        from lattice.modes.playlists import RuleError, compile_where

        with self.assertRaises(RuleError):
            compile_where("duration > 0 and bogus_field == 1")

    def test_division_rule_still_validates(self):
        # Runtime short-circuiting must survive: real tracks never carry a
        # zero duration, and per-track evaluation still avoids the ZeroDiv.
        self.assertIsNone(validate_rule("duration > 0 and bitrate / duration > 1"))

    def test_escaped_quote_keeps_and_literal(self):
        from lattice.modes.playlists import _pythonize_rule

        rule = "artist == 'O\\'Brien AND Co'"
        # The escaped quote stays inside the segment, so the AND inside the
        # literal is not rewritten to `and`.
        self.assertIn("AND", _pythonize_rule(rule))
        self.assertIsNone(validate_rule(rule))


class RuleGrammarExtensionTests(unittest.TestCase):
    """The v6.11.0 grammar: year and trackno fields plus the three
    whitelisted helpers; bad regexes fail up front, and == / in keep their
    exact case-sensitive semantics."""

    def _pred(self, rule):
        from lattice.modes.playlists import compile_where

        return compile_where(rule)

    def test_year_and_trackno_fields(self):
        from lattice.tags import TagBundle

        pred = self._pred("year >= 2020 and trackno == 1")
        self.assertTrue(pred(TagBundle(year=2021, trackno=1)))
        self.assertFalse(pred(TagBundle(year=2021, trackno=2)))
        self.assertFalse(pred(TagBundle(year=1999, trackno=1)))

    def test_helpers(self):
        from lattice.tags import TagBundle

        self.assertTrue(
            self._pred("icontains('jazz', genre)")(TagBundle(genre="Jazz Vocal"))
        )
        self.assertTrue(self._pred("ieq(genre, 'JAZZ')")(TagBundle(genre="jazz")))
        self.assertFalse(
            self._pred("ieq(genre, 'JAZZ')")(TagBundle(genre="jazz fusion"))
        )
        self.assertTrue(
            self._pred("matches('^Live', title)")(TagBundle(title="Live at the Fix"))
        )

    def test_exact_compare_stays_case_sensitive(self):
        from lattice.tags import TagBundle

        self.assertFalse(self._pred("genre == 'jazz'")(TagBundle(genre="Jazz")))

    def test_invalid_regex_refuses_up_front(self):
        from lattice.modes.playlists import RuleError, compile_where, validate_rule

        self.assertIn("invalid regex", validate_rule("matches('(', title)"))
        with self.assertRaises(RuleError):
            compile_where("matches('(', title)")

    def test_arbitrary_calls_still_refuse(self):
        self.assertIsNotNone(validate_rule("eval('1+1')"))
        self.assertIsNotNone(validate_rule("title.upper() == 'X'"))

    def test_helper_in_wrong_branch_still_refused(self):
        # The structural pass walks every node, not just the evaluated branch.
        self.assertIsNotNone(validate_rule("duration > 0 and bogus_field == 1"))


class WhereLayoutFallbackTests(unittest.TestCase):
    """--where evaluates with the same path-slot fallback --playlist rules
    have: an untagged file under Artist/Album matches artist == 'A'."""

    def test_layout_fallback_matches_untagged_track(self):
        from lattice.modes.playlists import compile_where

        pred = compile_where(
            "artist == 'A'",
            layout="{artist}/{album}",
            roots=["/lib"],
        )
        # A bare bundle with only the path: no artist tag at all.
        from lattice.tags import TagBundle

        self.assertTrue(pred(TagBundle(path="/lib/A/Album/01.mp3")))
        self.assertFalse(pred(TagBundle(path="/lib/B/Album/01.mp3")))
        # A tagged artist wins over the path slot.
        self.assertFalse(pred(TagBundle(artist="C", path="/lib/A/Album/01.mp3")))

    def test_compile_without_layout_stays_tag_only(self):
        from lattice.modes.playlists import compile_where
        from lattice.tags import TagBundle

        pred = compile_where("artist == 'A'")
        self.assertFalse(pred(TagBundle(path="/lib/A/Album/01.mp3")))


class BoolOpShortCircuitTests(unittest.TestCase):
    """Guarded rules must short-circuit: _eval_node used to evaluate every
    BoolOp operand eagerly, so `duration > 0 and bitrate / duration > 1`
    raised ZeroDivisionError (one stderr line per zero-duration track)."""

    def test_and_short_circuits_on_zero_duration(self):
        t = tag(duration_s=0.0, bitrate_kbps=320)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertFalse(
                _evaluate_rule("duration > 0 and bitrate / duration > 1", t, {})
            )
        self.assertEqual(err.getvalue(), "")

    def test_or_short_circuits_on_first_truthy_operand(self):
        t = tag(duration_s=5.0, bitrate_kbps=320)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertTrue(_evaluate_rule("duration > 1 or bitrate / 0 > 1", t, {}))
        self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
