# Security Policy

## Supported versions

Only the latest release line receives security fixes. `lattice --version`
prints what you are running; PyPI's latest matches `main`.

## Reporting a vulnerability

Use GitHub's private vulnerability reporting
(**Security → Report a vulnerability** on this repository) rather than a
public issue. You should hear back within a week.

## Scope notes

- lattice-music is a local tool: it reads the audio files you point it at.
  Reports print to stdout by default (since v6.5.0); `--output PATH` is what
  turns a report into a file. It modifies tags, audio, or folder layout only
  through the explicit write modes `--clean`, `--apestrip`, `--stripRatings`,
  `--embedArt`, `--flac2opus`, `--rerate`, `--lyrics`, `--replayGain`,
  `--retag`, `--genreTidy-apply`, and `--genreMap` (dry-run by default,
  `--apply` writes, always logged; `--ingest` sequences four of them), plus
  `--extractArt`, which writes `cover.jpg` files beside the audio by
  default.
- The integrity and ReplayGain modes shell out to `flac`, `ffmpeg`, and
  `rsgain` binaries found on `PATH` (or an explicit `--ffmpeg` path). The
  companion scripts in `scripts/` are deprecated thin launchers over the
  same package write modes, with apply-by-default contracts.
- Smart-playlist rules are evaluated by a whitelisted AST walker, never by
  `eval`; attribute access, calls, and subscripts in a rule are rejected.
- No telemetry and no auto-updates. The only network access is two
  read-only lookups, both opt-in parts of write modes: `--lyrics` against
  the open LRCLIB API, and `--embedArt --fetch` against the Cover Art
  Archive and the iTunes Search API (spec.md §5 carries the amended
  wording).
