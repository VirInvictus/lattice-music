"""docs/help.md is the checked-in render of the live help index (just help-doc)."""

import unittest
from pathlib import Path

from lattice import help as lattice_help

DOC = Path(__file__).resolve().parents[1] / "docs" / "help.md"


class HelpDocSyncTests(unittest.TestCase):
    def test_help_doc_exists(self):
        # The old skipUnless made a deleted docs/help.md skip silently and
        # leave CI green; a missing checked-in doc is a failure, not a skip.
        self.assertTrue(DOC.exists(), "docs/help.md is missing; run: just help-doc")

    def test_help_doc_matches_live_index(self) -> None:
        # color=False pins the plain-text face regardless of the runner's
        # TTY or ambient color env; the doc must never carry ANSI codes.
        self.assertEqual(
            DOC.read_text(encoding="utf-8"),
            lattice_help.render_index(color=False) + "\n",
        )


if __name__ == "__main__":
    unittest.main()
