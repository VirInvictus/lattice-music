"""Tests for --snapshot / --diff: the evidence half for every writer. The
diff contract is structural (moved / retagged / resized / added / removed),
pinned end to end against temp trees with the tag layer mocked where a
retag has to be simulated between two snapshots."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import lattice.modes.library as library_mod
from lattice.modes.library import (
    _load_snapshot,
    diff_snapshot,
    write_snapshot,
)
from lattice.tags import ReplayGainStatus, TagBundle

FIXTURE = Path(__file__).parent / "fixtures" / "library"
FLAC_SRC = FIXTURE / "Aphex Twin" / "Selected Ambient Works" / "01 - Xtal.flac"


class SnapshotRoundTripTests(unittest.TestCase):
    def test_snapshot_then_load_is_lossless(self):
        with tempfile.TemporaryDirectory() as td:
            track = Path(td) / "Album" / "01.flac"
            track.parent.mkdir(parents=True)
            track.write_bytes(b"st-xyz")
            out = Path(td) / "snap.tsv"
            write_snapshot([td], str(out), quiet=True)
            rows = _load_snapshot(str(out))
            self.assertIsNotNone(rows)
            self.assertIn(str(track), rows)
            row = rows[str(track)]
            self.assertEqual(row["size"], 6)
            self.assertEqual(row["rg"], (0, 0))

    def test_carriage_return_tag_round_trips(self):
        # A bare \r is a splitlines() break: unescaped it split a row in
        # two and silently dropped the track from --diff.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "Music"
            album = root / "Art" / "Album"
            album.mkdir(parents=True)
            from mutagen.flac import FLAC

            track = album / "01.flac"
            shutil.copy(
                Path(__file__).parent
                / "fixtures"
                / "library"
                / "Aphex Twin"
                / "Selected Ambient Works"
                / "01 - Xtal.flac",
                track,
            )
            audio = FLAC(str(track))
            audio["genre"] = "Rock\rIndie"
            audio.save()
            out = Path(td) / "snap.tsv"
            library_mod.write_snapshot([str(root)], str(out), quiet=True)
            rows = _load_snapshot(str(out))
            self.assertIn("Rock\rIndie", [r["genre"] for r in rows.values()])

    def test_malformed_numeric_cell_skips_the_row(self):
        # A hand-edited size cell used to raise an uncaught ValueError out
        # of --diff; the wrong-column rows were already skipped.
        with tempfile.TemporaryDirectory() as td:
            snap = Path(td) / "snap.tsv"
            header = "# lattice snapshot v1\n" + "\t".join(
                library_mod._SNAPSHOT_COLUMNS
            )
            snap.write_text(
                header
                + "\n"
                + "t.flac\tnot-a-number\t123\t\t\t\t\t00\n"
                + "ok.flac\t10\t123\t\t\t\t\t00\n",
                encoding="utf-8",
            )
            rows = _load_snapshot(str(snap))
            self.assertEqual(set(rows), {"ok.flac"})

    def test_non_snapshot_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            junk = Path(td) / "not-a-snapshot.tsv"
            junk.write_text("a\tb\tc\n", encoding="utf-8")
            self.assertIsNone(_load_snapshot(str(junk)))


class DiffTests(unittest.TestCase):
    def _tree(self, td: str) -> Path:
        album = Path(td) / "Album"
        album.mkdir(parents=True, exist_ok=True)
        (album / "01.flac").write_bytes(b"aaaa")
        (album / "02.flac").write_bytes(b"bb")
        return album

    def _snap(self, td: str, name: str = "snap.tsv") -> Path:
        out = Path(td) / name
        write_snapshot([td], str(out), quiet=True)
        return out

    def _diff(self, td: str, snap: Path, verbose: bool = False) -> tuple[int, str]:
        out = Path(td) / "diff.txt"
        rc = diff_snapshot([td], str(snap), str(out), quiet=True)
        return rc, out.read_text(encoding="utf-8")

    def test_unchanged_tree_diffs_clean(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td)
            snap = self._snap(td)
            rc, report = self._diff(td, snap)
            self.assertEqual(rc, 0)
            self.assertIn("No differences.", report)

    def test_move_is_not_removal_plus_addition(self):
        with tempfile.TemporaryDirectory() as td:
            album = self._tree(td)
            snap = self._snap(td)
            os.rename(album / "02.flac", album / "renamed.flac")
            _rc, report = self._diff(td, snap)
            self.assertIn("MOVED (1)", report)
            self.assertIn("-> Album/renamed.flac", report)
            self.assertNotIn("REMOVED", report)
            self.assertNotIn("ADDED", report)

    def test_added_and_removed_leftovers(self):
        with tempfile.TemporaryDirectory() as td:
            album = self._tree(td)
            snap = self._snap(td)
            (album / "01.flac").unlink()
            (album / "03.flac").write_bytes(b"new")
            _rc, report = self._diff(td, snap)
            self.assertIn("ADDED (1)", report)
            self.assertIn("REMOVED (1)", report)
            self.assertIn("03.flac", report)

    def test_resize_is_reported_with_sizes(self):
        with tempfile.TemporaryDirectory() as td:
            album = self._tree(td)
            snap = self._snap(td)
            (album / "01.flac").write_bytes(b"a" * 40)
            _rc, report = self._diff(td, snap)
            self.assertIn("RESIZED (1)", report)
            self.assertIn("(4 -> 40 bytes)", report)

    def test_retagged_shows_field_changes(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td)
            snap = self._snap(td)
            # Simulate a retag pass: the second walk sees different tags.
            retagged = TagBundle(
                title="t",
                trackno=1,
                genre="Metal",
                year=1985,
            )
            real = library_mod.read_tags_and_replaygain

            def fake(path):
                if path.endswith("01.flac"):
                    return (retagged, ReplayGainStatus(), (None, None))
                return real(path)

            with mock.patch.object(
                library_mod, "read_tags_and_replaygain", side_effect=fake
            ):
                _rc, report = self._diff(td, snap)
            self.assertIn("RETAGGED (1)", report)
            self.assertIn("genre (none) -> Metal", report)
            self.assertIn("year (none) -> 1985", report)

    def test_retagged_wins_over_resized(self):
        # A retag rewrites container headers, so a retagged file's size
        # usually changes too; sizing the section first buried every retag
        # behind RESIZED and the diff reported no tag changes at all.
        with tempfile.TemporaryDirectory() as td:
            album = self._tree(td)
            snap = self._snap(td)
            (album / "01.flac").write_bytes(b"a" * 40)  # resized AND retagged
            retagged = TagBundle(title="t", trackno=1, genre="Metal", year=1985)
            real = library_mod.read_tags_and_replaygain

            def fake(path):
                if path.endswith("01.flac"):
                    return (retagged, ReplayGainStatus(), (None, None))
                return real(path)

            with mock.patch.object(
                library_mod, "read_tags_and_replaygain", side_effect=fake
            ):
                _rc, report = self._diff(td, snap)
            self.assertIn("RETAGGED (1)", report)
            self.assertIn("genre (none) -> Metal", report)
            self.assertNotIn("RESIZED", report)

    def test_diff_against_a_non_snapshot_refuses(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td)
            junk = Path(td) / "junk.tsv"
            junk.write_text("nope\n", encoding="utf-8")
            out = Path(td) / "diff.txt"
            rc = diff_snapshot([td], str(junk), str(out), quiet=True)
            self.assertEqual(rc, 2)
            self.assertFalse(out.exists())


class TsvEscapeRoundTripTests(unittest.TestCase):
    """Literal backslash sequences must survive the TSV round-trip: the old
    chained .replace() unescaped its own escaping, so a path carrying a
    literal backslash-n came back as a real newline and corrupted diffs."""

    def test_round_trip_with_literal_escape_sequences(self):
        for s in ("Rock\\nRoll", "a\\tb", "back\\\\slash", "mix\\n\\\\t\\end", "plain"):
            self.assertEqual(
                library_mod._unescape_tsv(library_mod._escape_tsv(s)), s, repr(s)
            )

    def test_real_newlines_and_tabs_still_escape(self):
        s = "a\nb\tc\\d"
        escaped = library_mod._escape_tsv(s)
        self.assertNotIn("\n", escaped)
        self.assertNotIn("\t", escaped)
        self.assertEqual(library_mod._unescape_tsv(escaped), s)


if __name__ == "__main__":
    unittest.main()
