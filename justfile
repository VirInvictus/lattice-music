# lattice-music: PYTHONPATH=src is load-bearing (the site-packages copy is
# stale by design; the trap has bitten verification twice).

default:
    @just --list

test:
    PYTHONPATH=src python -m pytest tests/ -q

lint:
    ruff check src/ scripts/ tests/

fmt:
    ruff format src/ scripts/ tests/

version:
    @PYTHONPATH=src python -m lattice --version

# Regenerate docs/help.md from the live parser (pinned by tests/test_help_doc.py).
# The color env is pinned so a FORCE_COLOR=1 shell cannot bake ANSI codes
# into the checked-in doc.
help-doc:
    FORCE_COLOR=0 NO_COLOR=1 PYTHON_COLORS=0 PYTHONPATH=src python -m lattice --help > docs/help.md
