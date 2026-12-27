# lattice-music Application Specification

**Version:** 6.14.0\
**Language:** Python 3.14+  
**Dependencies:** `mutagen`, `tqdm`, `vir-tui`  
**License:** MIT

---

## 1. Mission Statement

lattice-music is a CLI toolkit for music collectors who manage their own libraries
outside of any player's database. It reads tags directly via mutagen, and is
player-agnostic by design. Every operation works from the filesystem and
embedded metadata, not from a proprietary database or cloud service. The
sanctioned external lookups are read-only: `--lyrics` queries the open
LRCLIB API (unauthenticated, GET-only) for lyrics to files already in the
library, and `--embedArt --fetch` queries the Cover Art Archive and the
iTunes Search API for covers (see §5).

Design philosophy: **one toolkit, every library maintenance task.** The standard collector
layout (`~/Music/ARTIST/ALBUM/01 - Track.flac`) is the default assumption. It is
configurable: the `layout` config key (or `--layout`) sets the pattern lattice-music
uses to recover artist/album/genre from a path, so a genre-first tree
(`{genre}/{artist}/{album}`) is fully supported.

---

## 2. Architecture

### 2.1 Layer-Based Package Design

The codebase is structured as a proper Python package (`src/lattice/`) managed by `pyproject.toml` (via Hatch). It is split by logical layers:
- `cli.py`: Command routing and argparse definitions.
- `tui.py`: Full-screen interactive curses interface.
- `help.py`: The two-level help registry (the categorized `--help` mode
  index and the per-mode `lattice help MODE` pages, all rendered from one
  source); `cli.py` intercepts the help paths before argparse.
- `tags.py`: Extraction logic (`TagBundle`) over mutagen.
- `norm.py`: Pure name and tag normalization rules (quote/dash folding, CP1252 mojibake repair, tag deduplication); zero I/O, shared by the write modes.
- `utils.py`: Shared utilities (progress bars, terminal formatting).
- `config.py`: Default constants, the default path-extraction `layout`, the tag-read worker count (`tag_workers`), and persistent library root configuration (`~/.config/lattice/config.json`).
- `vfs.py`: The shared dry-run virtual filesystem the moving write modes plan against.
- `modes/`: The individual operation features (e.g., `library.py`, `integrity.py`, `artwork.py`, `clean.py`, `apestrip.py`).

### 2.2 Tag Reading

All tag extraction runs through `get_all_tags()`, which returns a `TagBundle`
named tuple from a single `MutagenFile()` open. Format-specific tag field
mapping (ID3 for MP3, VorbisComment for FLAC/Opus/OGG, MP4 atoms for M4A)
is handled internally. Ratings are read from POPM, TXXX, or Vorbis comment
fields, compatible with foobar2000's `foo_quicktag` and most other taggers.
The canonical POPM bytes (1/64/128/196/255) map to whole stars regardless of
the frame's rater email; `FMPS_Rating`-style tags are read on their 0.0-1.0
scale; other values fall back to a magnitude heuristic (0-5, 0-10, 0-100,
0-255).
A file may carry several rating-ish keys at once (`rating` alongside
`album rating`, `love rating`, or a tagger's private key). Selection is
ranked, never first-match: the standard names win, an album-level rating ranks
last because it is not the track's rating, and ties break alphabetically. This
is a correctness requirement, not a preference: mutagen builds a Vorbis
comment's key list from a set, so first-match selection made the reported
rating depend on the interpreter's hash seed and vary between runs.
When a file is missing an artist, album, or genre tag, that field is recovered
from the file's path according to the configured `layout`.

Tag reads are serial by default. Threading them is a measured regression
(mutagen decodes in Python, so the GIL is held for everything but the file
open), but it can pay off on storage where an open genuinely blocks, so the
worker count is tunable: the `tag_workers` config key or the
`LATTICE_TAG_WORKERS` environment variable, as an integer or `auto`. This is
independent of `--workers`, which sizes the subprocess pool in the integrity
modes and is unaffected.

### 2.3 Supported Formats

`.mp3` · `.flac` · `.ogg` · `.opus` · `.m4a` · `.wav` · `.wma` · `.aac`

### 2.4 Standalone Binary

lattice-music can be compiled into a standalone native executable using **PyInstaller**.
The standalone entry point dispatches the frozen multiprocessing resource
tracker with its inherited file descriptor. User arguments go through the CLI.
This encapsulates the Python interpreter, dependencies (`mutagen`, `tqdm`, `vir-tui`), and the package code into a single self-contained binary, eliminating the need for end-users to install Python or configure `pip`.

### 2.5 Interactive TUI

When run with no arguments, the tool launches a full-screen curses TUI with:
- Arrow-key navigation with highlighted selection cursor
- Color-coded section groups (Library, Integrity, Artwork, Metadata,
  Maintenance, Settings)
- Styled Unicode box drawing for menus, prompts, and pause screens
- Fallback to typed numbered input if curses is unavailable

### 2.6 CLI Interface

Every mode is accessible via flags (`--library`, `--testFLAC`, etc.) for
scripting and automation. All modes accept `--root`, `--output`, `--workers`,
`--quiet`, and `--verbose` where applicable. `--where 'expr'` is the global
selector: it shares the `--playlist` rule engine's grammar and evaluates as a
scan-time predicate over each file's `TagBundle` (no index, no cache). It
scopes the library exports, `--stats`, and the tag-reading audits, and targets
`--genreTidy-build`/`--genreTidy-apply`/`--genreMap`/`--replayGain`
album-granularly: a rule matching any track of an album selects the whole
album, and no write mode ever acts on a partial album. Modes that never read
tags refuse `--where` with exit 2 rather than ignore it, and a blank
`--where` refuses too (option presence, not truthiness: an empty argument is
a caller mistake, not an unrestricted selection). `--root` is repeatable: several
libraries scan together in one pass and results aggregate across them (a
repeated path is de-duped). An optional `library_roots` array in the config
supplies default roots; the first-run prompt persists only the single
`library_root`.

The help surface is two-level: `lattice --help` prints a categorized mode
index (the same grouping the TUI menu uses), and `lattice help MODE` (or
`--MODE --help`) prints a full page for one mode with its own options, the
shared options that apply to it, and a worked example; an unknown topic
exits 2. Both render from one registry (`lattice/help.py`) whose option
applicability is pinned against the parser and the mode-support sets by the
test suite. Mode dispatch itself is unchanged.

---

## 3. Modes

| Mode | Flag | Description |
|------|------|-------------|
| Library tree | `--library` | Formatted text tree with artist/album/track/rating/genre |
| AI export | `--ai-library` | Token-efficient flat export for LLM recommendation prompts |
| AI wings | `--ai-wings` | Separate flat library files per genre for AI processing |
| Genre wings | `--all-wings` | Separate library tree file per genre |
| Database export | `--exportDb` | Export the library hierarchy (GENRE primary -> ARTIST -> ALBUM -> SONG) into a SQLite database rebuilt wholesale on every run: genres, artists, albums (dominant genre, contributing paths, year, ReplayGain and embedded-art coverage), per-track tags with duration/bitrate/ReplayGain dB, and a denormalized `v_track` view for one-line queries; `--output PATH` required (binary has no stdout form); a derived artifact, never read back by lattice |
| Statistics | `--stats` | Format breakdown, bitrate, ratings, genres, top artists |
| FLAC integrity | `--testFLAC` | Verify via `flac -t` (authoritative) or FFmpeg; classify each file into a severity tier |
| MP3 integrity | `--testMP3` | Decode via FFmpeg (demuxer forced from extension); classify into severity tiers |
| Opus integrity | `--testOpus` | Decode via FFmpeg; classify into severity tiers |
| WAV integrity | `--testWAV` | Decode via FFmpeg; classify into severity tiers |
| WMA integrity | `--testWMA` | Decode via FFmpeg; classify into severity tiers |
| Cover extraction | `--extractArt` | Extract embedded art with format priority ranking |
| Missing art | `--missingArt` | Report directories with no cover art |
| Art quality audit | `--auditArtQuality` | Report folder/embedded covers below a resolution threshold |
| Art mismatch audit | `--auditArtMismatch` | Compare embedded art against the folder cover per album: byte-identical (MATCH), a same-pixels re-encode, or a real dimension mismatch; folders carrying only one of the two are not findings |
| Duplicates | `--duplicates` | Four-section report: exact album dupes (cross-directory), within-folder multi-format pairs, fuzzy similar-name candidates, and track-level cross-library duplicates filtered by duration |
| Content-hash duplicate audit | `--auditAudioDupes` | Byte-level duplicate detection, tags never read: exact-file sha256, audio-stream sha256 (container tag regions parsed out: ID3v2/ID3v1/APEv2 on MP3, FLAC metadata blocks, MP4 mdat boxes), and raw first/last 64KB sampled matches for the remaining formats |
| Library health digest | `--health` | One screen of finding counts across the existing lenses (tag completeness, bitrate floor, ReplayGain coverage, art, strays, playlist checks, exact-duplicate albums, worst health scores), each file's tags read once and fed to every lens; every row points at the full-report mode; read-only, always exits 0 |
| Library health score | `--healthScore` | Per-album score out of 100 aggregating tag completeness, ReplayGain coverage, art presence/resolution, and the bitrate floor, with per-bucket deductions; read-only, no decode scans |
| Tag audit | `--auditTags` | Report files missing title, artist, track number, or genre |
| Junk frame audit | `--auditJunkFrames` | Audit MP3 ID3v2 tags read-only for obsolete frames (v2.3 leftovers and v2.2 three-letter names, loaded raw so mutagen's upgrade cannot hide them), empty text frames, and nonstandard iTunes-era frames (reported so keeping them is a choice) |
| Album consistency audit | `--auditAlbums` | Per-album consistency: mixed codecs in one folder, track-number gaps and duplicates over 1..max, and missing, partial, or divergent year tags (the year read is part of `TagBundle`) |
| Bitrate audit | `--auditBitrate` | Report files below a configurable bitrate floor |
| ReplayGain audit | `--auditReplayGain` | Report per-album ReplayGain coverage (missing / partial / no album gain / OK); Opus R128 gain counts as tagged |
| ReplayGain verification | `--verifyReplayGain` | Re-measure each album read-only via `rsgain custom -O -s s` (the writer's own engine) and report stored gains disagreeing with the fresh measurement by more than `--tolerance` at the reference each file's key family implies (replaygain_* keys at the assumed `--target-lufs`; Opus R128 keys at the R128 -23 LUFS baseline); clip-adjusted rows are reported, never flagged OFF; requires `rsgain` |
| Stray-file audit | `--auditStrays` | Report audio at the wrong depth for the configured layout, loose tracks beside album folders, hidden-dir audio, and unrecognized non-audio files in album folders |
| Smart playlist | `--playlist` | Generate an `.m3u` from a dynamic rule (e.g. `rating >= 4 and genre == 'Jazz'`) |
| Playlist check | `--checkPlaylists` | Verify the library's `.m3u`/`.m3u8` playlists: missing `#EXTM3U` headers and entries whose target no longer exists (relative entries resolve against the playlist's own directory) |
| Snapshot | `--snapshot` | Write a per-file library snapshot TSV (path, size, mtime, track/rating/genre/year, ReplayGain presence); the `--diff` baseline |
| Snapshot diff | `--diff SNAPSHOT` | Replay a snapshot against the current tree: MOVED (size+mtime preserved at a new path), RETAGGED (per-field old -> new; wins over RESIZED, since a retag usually changes the bytes too), RESIZED (no tag changes, different bytes), ADDED, REMOVED |
| Preservation manifest | `--manifest` | Write a read-only versioned JSON audio preservation manifest for one root with root-relative POSIX identities (no absolute paths or exported file/lyric contents): distinct full-file SHA-256, parsed encoded-stream SHA-256 (MP3/FLAC/M4A; unsupported or malformed containers stay unverified, never using samples or duration as proof), RFC 9639 FLAC STREAMINFO decoded-PCM MD5, optional full decoded-PCM SHA-256 via `ffmpeg` (`--decode-pcm`, recording decoder version), and optional album-associated artwork/cue/log/lyrics/extras (`--include-extras`, hashes and identities only) |
| Verify manifest | `--verifyManifest MANIFEST` | Compare a durable `--manifest` JSON baseline against a live root (safe across relocated roots) or an independently supplied replica manifest (`--replica`). Reports ok, changed (distinguishing whole-file retags with intact encoded audio from byte/content drift), missing (including album artifacts), unknown, partial (incomplete traversal or unverified decoded-PCM evidence), and unexpected entries; strictly read-only, never resets the baseline; `--json` and `--fail-on-findings` supported |
| Clean | `--clean` | Consolidate fragmented album folders (quote/dash/case variants) with opt-in name (`--normalize-names`, `--normalize-filenames`) and tag (`--normalize-tags`) normalization passes. Hidden directories are skipped. A library-wide track artist match preserves distinct album artist credits. Write mode, dry-run by default |
| APEv2 strip | `--apestrip` | Remove stray APEv2 tags from MP3s (`--keep-metadata` to save sole-source fields to ID3 before stripping, `--repair-malformed` for tags mutagen cannot parse). A failed ID3 save keeps the APEv2 source. Preview errors exit 1. Write mode, dry-run by default |
| Rating strip | `--stripRatings` | Delete rating tags wherever they carry a nonzero value: MP3 POPM frames and rating TXXX frames plus the APEv2 `Rating` key, Vorbis rating/score/stars keys, MP4 rate/rating atoms, ASF rating attributes: the same sources `get_all_tags` decodes, through shared helpers so reader and stripper cannot drift; zero-valued shells and play-count-only POPM frames survive, nothing else is touched; an untagged container plans as clean; write mode, dry-run by default, log `<root>/stripratings.log`; --apply refuses roots that overlap a config `rating_protected_roots` entry and audio symlinks into protected trees, using resolved paths and permitting the staging inbox inside a protected tree |
| Lyrics fetch | `--lyrics` | Match each track against the LRCLIB API and write its synced lyrics as a same-basename `.lrc` sidecar beside the audio (`--lyrics-force` to overwrite, `--lyrics-sleep` for request pacing); instrumental and plain-only matches are reported, never written. Interrupted responses are retried and recorded per track if retries are exhausted. Write mode, dry-run by default |
| ReplayGain write | `--replayGain` | Scan and write ReplayGain 2.0 gain/peak tags album-by-album via `rsgain` (album = one folder, rescanned whole; `--skip-tagged` skips fully-tagged albums as a unit, `--target-lufs` for a custom target, `--threads` for the scan); requires `rsgain` (exit 2 without it on a real run); write mode, dry-run by default |
| Genre rewrite | `--retag DIR GENRE [GENRE...]` | Hard-overwrite the genre tag(s) on one album directory (the package's one genre-write path; MP3 writes clear APEv2/TXXX:GENRE/ID3v1 as they save ID3v2.3 + refreshed v1), or strip junk ID3 frames with `--strip-junk` (detection shared with `--auditJunkFrames`); dir-scoped (single positional, no root walk); write mode, dry-run by default |
| Genre authority build | `--genreTidy-build` | Scan (read-only through the shared scanner) and write the editable artist-to-genre authority TSV map (`--map`; default `<root>/genre_map.tsv`); re-runs preserve edits and append only new artists; compilations are flagged EXCLUDED, never enforced |
| Genre authority apply | `--genreTidy-apply` | Retag every album whose genre is not on its artist's map line to the line's first (canonical) genre, through the package's one genre-write path; write mode, dry-run by default, log `<root>/genre_tidy.log` |
| Import ritual | `--ingest` | Sequence the import stages over one root: stripRatings (over the staging inbox only; the ritual never rating-strips the filed library), then genreMap, then apestrip, then clean --all, then the post-state health digest. Clean and health both use Genre/Artist/Album after a successful apply of genreMap. When present, the staging inbox must be a real top-level directory, and a supplied baseline must be a readable snapshot before any stage runs. A failed baseline diff makes the run fail. Dry-run by default, `--apply` runs the stages behind per-stage confirmations (auto-proceeded on a non-TTY or under `--json`); each stage keeps its own dry-run/apply contract and log, and the one summary file (`<root>/ingest_summary.txt`, `--output` to name it, `-` to stream it to stdout) points into them; sequencing only, no new write verb |
| Genre folder map | `--genreMap` | Restructure a flat Artist/Album library into Genre/Artist/Album, moving each album folder under its dominant genre tag (depth-aware classify, live genre-vocabulary gate, `Unfiltered/` staging-inbox semantics, `--only-genre` staged rollout, `--refile-mismatched`, `--allow-new-genre`); mv-only on one filesystem, destinations never overwritten, emptied sources pruned; the package's one folder-moving mode: dry-run by default, `--apply` performs, every move appended to a manifest TSV written ahead of the rename (a pending intent row flushed and fsynced first, the completed row after; a move whose undo record cannot be made durable is refused) that `--revert` replays in reverse (a revert carries its own `--json` run summary and refuses `--where`: a recorded manifest has no tag rows for a rule to select) |
| Cover embed | `--embedArt` | Embed each album folder's cover image into the folder's audio files that carry no embedded art (files that already have art are never touched); `--fetch` additionally fetches a `cover.jpg` for folders with no art at all (the Cover Art Archive first when the file carries a MusicBrainz release ID, else the iTunes Search API with a candidate artist/album match), validating the download is a real JPEG/PNG at least `--min-art-res` on its short side, not severely non-square, and taking https URLs only (a read-only lookup, the package's other network touchpoints beside `--lyrics`); write mode, dry-run by default, log `<root>/embedart.log` |
| FLAC to Opus | `--flac2opus` | Encode each FLAC to a same-stem Opus via `ffmpeg` (`--bitrate`, default 128k; `--workers` parallelizes the pool) using a unique exclusive same-directory staging file, copy tags and cover art with mutagen (the FLAC's own `REPLAYGAIN_*` stamps are not copied), verify post-save duration, copied metadata coverage, and an independent `ffmpeg` decode pass, fsync and hash the candidate, and publish through an atomic no-clobber commit (refusing late destination collisions and unproven replace fallbacks). Before retiring a source FLAC (`--keep-flac` keeps it), re-verify its exact byte digest and regular-file identity under the safe root boundary; a mismatch, foreign source, or interrupted commit fails closed and retains the source. In `--dest` mirror mode, `--refresh` stages and verifies before atomically replacing only an unchanged prior mirror file (never pre-deleting it). Requires `ffmpeg` (exit 2 without it); write mode, dry-run by default, log `<root>/flac2opus.log` |
| Rating reconcile | `--rerate` | Rewrite exactly the two POPM bytes DeaDBeeF and foobar2000 read differently (127 -> 64, 254 -> 196) so both players show the same stars; MP3/POPM only, the remap keys on the byte alone (no email filter), foobar's canonical bytes and MusicBee's are left alone, idempotent; write mode, dry-run by default, log `<root>/rerate.log` |

---

## 4. Output

Report modes print to stdout by default: omitting `--output` (or passing
`-` explicitly) streams the report to the terminal, and `--output PATH` is
the only way a report becomes a file, so a read run litters no default
`.txt` into the caller's working directory. The multi-file exports
(`--all-wings`, `--ai-wings`) keep their output directories. `--exportDb` is
the one mode with no stdout form: it writes a binary SQLite database, so
`--output PATH` is required and a missing or `-` target refuses with exit 2.
Results are
grouped by severity or category with headers and relative paths; designed
for human reading. `--json` swaps the report for a machine-readable JSON
document (the uniform envelope `{mode, root, findings, payload}` for stats
and the tag-reading audits; a run summary with counts and the
`dry_run` flag for the write modes). In JSON mode stdout carries
nothing but the document: the human intro banners print in text mode only.
`--fail-on-findings` makes an audit exit 1 when it has findings (the default
stays 0) so a cron/CI job can gate on a clean report; refusals stay exit 2
and an interrupt stays 130.

### 4.1 Integrity Severity Tiers

The integrity scanners classify every file rather than emitting a binary
pass/fail, because a decoder complaint is not by itself evidence of damaged
audio (ffmpeg reports decode errors on files that play start to finish):

- **CORRUPT**: could not decode through (tool exited non-zero / could not open),
  a FLAC that lost sync *before* its declared sample count (true truncation), or
  a failed FLAC decode whose STREAMINFO could not be read (no declared total to
  compare against, so "audio intact" cannot be claimed).
- **SUSPECT**: decoded to the end but the tool complained; usually plays. Also
  a FLAC that decoded every declared sample and then hit trailing data.
- **METADATA**: only tag/container parse warnings; the audio is unaffected.
- **OK**: clean decode.

CORRUPT and SUSPECT are always listed; METADATA and OK are summarized and listed
only with `--verbose`. The process exit code is `1` only when at least one file
is CORRUPT. A scan with no decoder available (ffmpeg missing, or neither flac
nor ffmpeg for FLAC) exits `2` instead of reporting unverified files as OK.

All five integrity scans (FLAC, MP3, Opus, WAV, WMA) support `--resume`: each run persists its
verdicts to a transient `<output>.progress.json` beside the report, an
interrupted run leaves that state behind, and a resumed run reuses recorded
verdicts (only when the verification tool and roots are unchanged) and scans
only the remainder, still producing the full report. Verdicts recorded for
files that no longer exist, or whose size or mtime moved since they were
recorded (a repaired or re-encoded file), do not ride the resume into the
report; entries without the freshness stats (an older cache) re-verify too. A
completed scan deletes the state. A stdout report (the default)
anchors no state file, so a stdout run persists nothing and `--resume`
without `--output` refuses with exit 2.

---

## 5. What lattice-music Is Not

- **Not a player.** It reads tags; it does not play audio.
- **Not a tagger.** It reads metadata; it writes metadata only via the explicit
  write modes `--clean`, `--apestrip`, `--stripRatings`, `--rerate`,
  `--replayGain`, `--retag`, `--genreTidy-apply`, and `--embedArt` (opt-in via
  `--apply`, logged, dry-run by
  default; `--replayGain` shells out to `rsgain` and requires it on PATH for a
  real run; `--retag` is dir-scoped to a single album directory;
  `--stripRatings` deletes rating tags only: the sources `get_all_tags`
  decodes, nonzero values only, so zero-valued shells and play-count-only POPM
  frames survive, and its per-format source lists come from the same helpers
  the reader uses, so a tag the stripper would remove is always a tag the
  reader would decode. Apply refuses roots that overlap a rating-protected
  root or audio links into one, with a staging inbox exception; `--rerate` rewrites exactly the two POPM bytes
  DeaDBeeF and foobar2000 read differently, nothing else;
  `--embedArt` writes only pictures into files that carry none).
  It reorganizes the tree
  only via the explicit `--genreMap` mode, which moves album folders under
  their dominant genre with `mv`-only semantics on one filesystem (a move is a
  rename, so tags and audio bytes are never read or rewritten by it), dry-run
  by default with `--apply` to perform, every move appended to a manifest TSV
  written ahead of the rename (a pending intent row flushed and fsynced
  before it, the completed row after; a move whose undo record cannot be
  made durable is refused) that `--revert` replays in reverse. It re-encodes
  audio only via the explicit `--flac2opus` mode: a same-stem Opus written
  through a unique exclusive same-directory staging file, verified after tag
  save (duration, metadata coverage, independent decode check, fsync, and full
  SHA-256 digest), published atomically with no-clobber semantics (refusing
  late destination collisions and unproven replace fallbacks; `--dest --refresh`
  uses bounded atomic replacement only after checking the prior mirror digest
  and never pre-deletes it), with the source FLAC retired only after its exact
  pre-encode byte identity is re-verified under the safe root boundary
  (`--keep-flac` keeps it), a pre-existing same-stem `.opus` never touched,
  and any failure or interrupted commit retaining the original FLAC on disk. A
  failed source removal also leaves the committed Opus on disk. Every other
  mode writes no tags and no
  audio: its only outputs are the reports and playlists it writes outside the
  library, cover art extracted by `--extractArt`, the `.lrc` sidecar files
  `--lyrics` writes beside audio files when applied (audio files themselves are
  never touched by it), and the transient `--resume` state file beside an
  integrity report.
- **Not a database.** It walks the filesystem every time; there is no index it
  consults. The `--exportDb` mode writes a SQLite snapshot of the library as a
  derived artifact, rebuilt wholesale on every run and never read back by
  lattice, so the filesystem stays the only source of truth.
- **Not a sync tool.** It does not interact with cloud services or devices. The
  only network traffic is read-only lookup: `--lyrics` against the open LRCLIB
  API (it fetches lyrics for files already in the library), `--embedArt
  --fetch` against the iTunes Search API, and `--embedArt --fetch` against the
  Cover Art Archive (fetching a cover image for folders with no art at all
  after confirmation; the Cover Art Archive is consulted first when the file
  carries a MusicBrainz release ID tag, with iTunes as the fallback).
  A fetched cover is accepted only after it validates: the candidate's
  artist/album must match the folder's tags (case-insensitively), the image
  must be a real JPEG/PNG, at least `--min-art-res` on its short side, and
  not severely non-square. Artwork requests and redirects require HTTPS, with
  an 8 MiB limit per response. Downloaded and extracted covers are committed
  atomically. An extraction write failure exits 1.

## 6. Companion Scripts

All nine `scripts/` helpers are now thin launchers over the package's write
modes; nothing is implemented there anymore, so a script and its
`lattice --*` mode cannot drift. Since 6.7.0 every launcher prints a
deprecation line to stderr pointing at its mode: `--embedArt` folded
`slipcover.py`, `--flac2opus` folded `flac2opus.py`, and `--rerate` folded
`rerate.py` (the last three standalone implementations). The launchers keep
their historical CLIs (apply-by-default where the script always applied, so
aliases and cron don't change), and the directory retires once the aliases
and cron that hit the launchers are migrated to the `lattice --*` modes;
the retirement release is whatever comes after that migration, not a named
version. After that, the package modes are the only entry points.
