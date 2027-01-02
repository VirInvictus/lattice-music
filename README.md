<p align="center">
  <img src="logo.svg" alt="lattice-music" width="420">
</p>

<p align="center">
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.14%2B-blue" alt="Python 3.14+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="License: MIT"></a>
  <a href="https://github.com/VirInvictus/lattice-music/actions/workflows/ci.yml"><img src="https://github.com/VirInvictus/lattice-music/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
  <a href="https://pypi.org/project/lattice-music/"><img src="https://img.shields.io/pypi/v/lattice-music" alt="PyPI version"></a>
</p>

<p align="center">
  <img src="docs/screenshots/tui.png" alt="lattice-music's curses TUI: a menu grouped into Library, Integrity, Artwork, Metadata, Maintenance, and Settings sections">
</p>

lattice-music is a command-line and interactive terminal toolkit for managing, auditing and preserving file-based music collections. Verify audio integrity, find duplicate recordings, audit tags and artwork, measure ReplayGain, generate smart playlists and export searchable library inventories. Create snapshots and checksum manifests, build portable Opus mirrors, reconcile genres and apply reviewed tag or folder changes. Audio files are left untouched by default.

> **Read-only by default.** lattice-music reads tags and decodes audio, and it writes only reports, playlists, extracted cover art, and `.lrc` lyrics sidecars. The eleven exceptions are the explicit write modes: `--clean` (consolidate fragmented album folders, optionally normalize names and tags), `--apestrip` (remove stray APEv2 tags from MP3s), `--stripRatings` (delete rating tags carrying a nonzero rating), `--embedArt` (embed each folder's cover into its artless audio files; `--fetch` pulls a cover from the Cover Art Archive or iTunes, validated), `--flac2opus` (convert FLAC to same-stem Opus and retire the sources), `--rerate` (reconcile DeaDBeeF/foobar2000 POPM rating bytes), `--lyrics` (fetch synced lyrics from the LRCLIB API into `.lrc` sidecars beside your audio), `--replayGain` (write ReplayGain 2.0 tags via `rsgain`), `--retag` (rewrite genre tags on one album directory), `--genreTidy-apply` (reconcile genre tags to an artist-to-genre authority map), and `--genreMap` (reorganize the tree into Genre/Artist/Album; the package's one folder-moving mode, reversible through its manifest). `--ingest` sequences four of them as the import ritual. All are dry-run by default, write only on `--apply`, and log every change. The companion scripts in `scripts/` are deprecated launchers over these modes (retiring once the aliases and cron that hit the launchers are migrated; the retirement release is whatever comes after that migration, not a named version) and also **do** modify files (tags, rating bytes, folder layout). See [Write modes](#write-modes) and [Companion scripts](#companion-scripts).

> **Note:** This is actively maintained software: bug fixes land as they come, and the audit-mode family keeps growing (see the Features table). It is thoroughly tested and known to be fully functional on the primary development environment: **Fedora Linux 44 (Workstation Edition)** on **Python 3.14**, with `flac` and `ffmpeg` from the Fedora repositories. While it is pure Python and should be cross-platform, this specific setup is the only officially tested environment.

## Contents

- [Why this exists](#why-this-exists)
- [Features](#features) · [Sample output](#sample-output)
- [Installation](#installation) · [Requirements](#requirements)
- [Usage](#usage)
- [Library health digest](#library-health-digest) · [Machine output](#machine-output---json---output-----fail-on-findings) · [The `--where` selector](#the---where-selector)
- Modes: [Write modes](#write-modes) · [Importing new music](#importing-new-music-the-circuit) · [AI library export](#ai-library-export) · [Genre wings](#genre-wings) · [Multi-root scanning](#multi-root-scanning) · [Integrity checks](#integrity-checks) · [Library statistics](#library-statistics) · [Cover art extraction](#cover-art-extraction) · [Color output](#color-output) · [Supported formats](#supported-formats)
- [Architecture](#architecture)
- [Help](#help)
- [Companion scripts](#companion-scripts) (destructive): [`retag.py`](#retagpy) · [`genre_tidy.py`](#genre_tidypy) · [`rerate.py`](#reratepy) · [`cleaner.py`](#cleanerpy) · [`genre_foldermap.py`](#genre_foldermappy) · [`replaygain.py`](#replaygainpy) · [`apestrip.py`](#apestrippy) · [`slipcover.py`](#slipcoverpy) · [`flac2opus.py`](#flac2opuspy)
- [Credits & Acknowledgements](#credits--acknowledgements) · [Support](#support)

## Why this exists

Modern music players often hide your library behind proprietary databases. lattice-music is built for collectors who treat the filesystem as the source of truth. It reads tags directly via `mutagen`, ensuring your library is portable and player-agnostic.

## Features

| Mode | Flag | Description |
|------|------|-------------|
| **Library tree** | `--library` | Builds a formatted text tree with artist/album/track/rating/genre |
| **AI library export** | `--ai-library` | Token-efficient flat export for LLM recommendation prompts |
| **Genre wings** | `--all-wings` | Generates a separate library tree file for each genre |
| **AI wings** | `--ai-wings` | Generates separate AI-friendly flat library files per genre |
| **Database export** | `--exportDb` | Exports the library hierarchy (GENRE primary -> ARTIST -> ALBUM -> SONG) into a SQLite database rebuilt wholesale on every run: per-track tags with duration, bitrate, and ReplayGain dB, album genre/paths/year/art coverage, and a denormalized `v_track` view for one-line SQL queries. `--output` required (binary has no stdout form); a derived artifact, never read back by lattice |
| **Smart Playlist** | `--playlist` | Generates an .m3u playlist based on a dynamic rule (e.g. `rating >= 4`) |
| **Where selector** | `--where EXPR` | Scopes a scan to tracks matching the rule expression (the `--playlist` grammar: rating, genre, artist, album, title, duration, bitrate, year, trackno, plus the `icontains`/`ieq`/`matches` helpers) across the library exports, `--stats`, the tag-reading audits, and `--flac2opus` `--dest`, and targets the write modes album-granularly (any matching track selects the whole album) |
| **Playlist check** | `--checkPlaylists` | Verifies the library's .m3u playlists: missing #EXTM3U headers and entries whose target no longer exists |
| **Library statistics** | `--stats` | Library-wide statistics: format breakdown, bitrate, ratings, genres, top artists |
| **FLAC integrity** | `--testFLAC` | Verifies FLAC via `flac -t` (authoritative) or FFmpeg; sorts files into severity tiers |
| **MP3 integrity** | `--testMP3` | Decodes MP3 through FFmpeg (demuxer forced); sorts files into severity tiers |
| **Opus integrity** | `--testOpus` | Decodes Opus through FFmpeg; sorts files into severity tiers |
| **WAV integrity** | `--testWAV` | Decodes WAV through FFmpeg; sorts files into severity tiers |
| **WMA integrity** | `--testWMA` | Decodes WMA through FFmpeg; sorts files into severity tiers |
| **Cover art extraction** | `--extractArt` | Extracts embedded art to `cover.jpg` with format priority ranking |
| **Missing art report** | `--missingArt` | Lists directories with no cover art (folder or embedded) to text |
| **Art quality audit** | `--auditArtQuality` | Reports extracted/folder covers below a resolution threshold |
| **Art mismatch audit** | `--auditArtMismatch` | Compares embedded art against folder covers: byte-identical, same-pixels re-encodes, and real mismatches |
| **Duplicate detection** | `--duplicates` | Four-section report: exact album dupes across directories, within-folder multi-format pairs, fuzzy similar-name candidates, and track-level dupes filtered by duration |
| **Content-hash duplicate audit** | `--auditAudioDupes` | Byte-level duplicate detection: exact-file sha256, audio-stream sha256 (tags parsed out, so retagged copies match), and head/tail 64KB sampling; catches renamed and retagged dupes the tag-based report misses |
| **Tag audit** | `--auditTags` | Reports files missing title, artist, track number, or genre to text |
| **Junk frame audit** | `--auditJunkFrames` | Audits MP3 ID3v2 tags for junk: obsolete v2.3/v2.2 frames, empty text frames, and nonstandard iTunes-era frames (reported, never called junk) |
| **Album consistency audit** | `--auditAlbums` | Per-album consistency: mixed codecs in one folder, track-number gaps and duplicates, and missing or divergent year tags |
| **Bitrate audit** | `--auditBitrate` | Reports files falling below a minimum bitrate floor |
| **ReplayGain audit** | `--auditReplayGain` | Reports per-album ReplayGain coverage (missing, partial, no album gain, OK); Opus R128 gain counts as tagged |
| **ReplayGain verification** | `--verifyReplayGain` | Re-measures every album read-only with `rsgain` and reports stored gains that disagree with the fresh measurement (with a per-row clip-protection exemption). Reference-aware: R128-tagged files verify at the -23 LUFS baseline their format implies, replaygain_* files at `--target-lufs` |
| **Stray-file audit** | `--auditStrays` | Reports audio outside the layout's album depth, loose tracks, hidden-dir audio the scanners prune silently, and unrecognized non-audio files in album folders |
| **Library health digest** | `--health` | One screen of finding counts across the existing lenses from a single walk (tags, bitrate, ReplayGain, art, strays, playlists, duplicate albums, worst scores), with pointers to the full reports; always exits 0 |
| **Library health score** | `--healthScore` | Per-album score out of 100 aggregating tag completeness, ReplayGain coverage, art, and the bitrate floor, with point-by-point deductions |
| **Clean (write)** | `--clean` | Consolidates fragmented album folders; opt-in `--normalize-names`/`--normalize-filenames`/`--normalize-tags` passes. Dry-run by default, `--apply` to write |
| **APEv2 strip (write)** | `--apestrip` | Removes stray APEv2 tags from MP3s (`--keep-metadata` to migrate first, `--repair-malformed` for broken tags). Dry-run by default, `--apply` to write |
| **Rating strip (write)** | `--stripRatings` | Deletes rating tags carrying a nonzero rating: POPM frames and rating TXXX frames plus the APEv2 `Rating` key on MP3s, Vorbis rating/score/stars keys on FLAC/OGG/Opus, rate/rating atoms on M4A, rating attributes on WMA: the same sources the library reader decodes. Zero-valued shells and play-count-only POPM frames survive; genre, comments, and covers are never touched. Dry-run by default, `--apply` to write |
| **Lyrics fetch (write)** | `--lyrics` | Fetches synced lyrics from the LRCLIB API into same-basename `.lrc` sidecars (`--lyrics-force` to overwrite, `--lyrics-sleep` to pace requests). Dry-run by default, `--apply` to write |
| **ReplayGain write** | `--replayGain` | Scans and writes ReplayGain 2.0 gain/peak tags album-by-album via `rsgain` (`--skip-tagged` to skip fully-tagged albums as a unit, `--target-lufs` for a custom target, `--threads` to parallelize the scan). Dry-run by default, `--apply` to write |
| **Genre rewrite (write)** | `--retag` | Hard-overwrites the genre tag(s) on one album directory: `--retag DIR GENRE [GENRE...]`, clearing the hidden MP3 genre spots (APEv2, `TXXX:GENRE`, the ID3v1 byte) as it writes; `--strip-junk` strips junk ID3 frames instead. Dry-run by default, `--apply` to write |
| **Genre authority build** | `--genreTidy-build` | Scans the library (read-only) and writes the editable artist-to-genre authority map TSV (`--map` to override `<root>/genre_map.tsv`); re-runs preserve your edits and only append new artists |
| **Genre authority apply (write)** | `--genreTidy-apply` | Retags every album whose genre is not on its artist's map line, collapsing it to the line's first (canonical) genre; compilations are never touched. Dry-run by default, `--apply` to write |
| **Import ritual (write)** | `--ingest` | One command for the standard import circuit: stripRatings over the staging inbox (never the filed library), then genreMap, then apestrip, then `--clean --all`, then the post-state health digest (`--baseline` adds a snapshot diff). Dry-run by default, `--apply` runs the stages behind per-stage confirmations; each stage keeps its own log |
| **Genre folder map (write)** | `--genreMap` | Restructures a flat Artist/Album library into Genre/Artist/Album, moving each album folder under its dominant genre tag (`--only-genre` for a staged rollout, `--refile-mismatched` to follow a retag pass, `--allow-new-genre` to lift the vocabulary gate, `--staging` for the Unfiltered/ inbox). Mv-only on one filesystem; dry-run by default, `--apply` performs, every move lands in a manifest TSV that `--revert` replays in reverse |
| **Cover embed (write)** | `--embedArt` | Embeds each album folder's cover image into its audio files that lack embedded art (`--fetch` downloads a validated cover for folders with no art at all: the Cover Art Archive first when the file carries a MusicBrainz release ID, else the iTunes Search API with a candidate artist/album match; the download must pass the `--min-art-res` floor and the aspect check). Dry-run by default, `--apply` to write |
| **FLAC to Opus (write)** | `--flac2opus` | Converts FLAC files to same-stem Opus via ffmpeg (`--bitrate`, default 128k; `--workers` for the pool), verifies duration and copies tags/art with mutagen, then atomically commits and deletes the FLAC (`--keep-flac` keeps it); pre-existing same-stem `.opus` files are never touched. `--dest MIRROR` builds a portable Opus mirror instead (sources kept, existing mirrors skipped, `--refresh` re-encodes on a newer source, album covers ride along, `--where` targets albums). Requires ffmpeg. Dry-run by default, `--apply` to convert |
| **Rating reconcile (write)** | `--rerate` | Rewrites the two POPM bytes DeaDBeeF and foobar2000 read differently (127 -> 64, 254 -> 196) so both players show the same stars; MP3/POPM only, idempotent, everything else untouched. Dry-run by default, `--apply` to rewrite |
| **Snapshot** | `--snapshot` | Writes a per-file library snapshot TSV (path, size, mtime, key tags, ReplayGain presence) for before/after evidence |
| **Snapshot diff** | `--diff SNAPSHOT` | Replays a snapshot against the current tree: moved, retagged, resized, added, and removed files (a retag wins over a resize, since retagging changes the bytes too) |
| **Preservation manifest** | `--manifest` | Writes a read-only portable JSON audio preservation manifest (root-relative paths, no absolute paths or lyric contents) separating full-file SHA-256, parsed encoded-stream SHA-256, RFC 9639 FLAC STREAMINFO decoded-PCM MD5, optional `--decode-pcm` SHA-256 with ffmpeg version, and optional `--include-extras` album sidecar hashes |
| **Verify manifest** | `--verifyManifest MANIFEST` | Verifies a live tree (including relocated roots) or an independently supplied `--replica` manifest against a baseline preservation manifest with `ok`/`changed`/`missing`/`unknown`/`partial`/`unexpected` outcomes, `--json`, and `--fail-on-findings`; read-only, never resets the baseline |
| **Version** | `--version` | Prints version and exits |

Running with no arguments launches an interactive TUI: a full-screen curses interface with arrow-key navigation, color-coded section groups (Library, Integrity, Artwork, Metadata, Maintenance, Settings), and a highlighted selection cursor. Menus, parameter prompts, and pause screens all render inside styled Unicode boxes for a consistent experience. Library tree, AI export, and genre wings live in a dedicated submenu; Maintenance carries twelve entries behind yes/no confirms (ten write modes plus the genreTidy map builder and the ingest ritual, with `--embedArt` sitting in the Artwork section). Long reports open in a scrollable, pannable results pager with `/` search and `n`/`N` match jumping. Falls back to typed input if curses is unavailable.

## Sample output

```
ARTIST: Ólafur Arnalds
  ├── ALBUM: Found Songs (Neo-Classical)
      ├── SONG: 01. Ólafur Arnalds — Erla's Waltz (flac) [★★★★★ 5.0/5]
      ├── SONG: 02. Ólafur Arnalds — Raein (flac) [★★★★★ 5.0/5]
      ├── SONG: 03. Ólafur Arnalds — Romance (flac) [★★★★★ 5.0/5]
      ├── SONG: 04. Ólafur Arnalds — Allt varð hljótt (flac) [★★★★★ 5.0/5]
      ├── SONG: 05. Ólafur Arnalds — Lost Song (flac) [★★★★★ 5.0/5]
      ├── SONG: 06. Ólafur Arnalds — Faun (flac) [★★★★★ 5.0/5]
      └── SONG: 07. Ólafur Arnalds — Ljósið (flac) [★★★★★ 5.0/5]
```

Genre tags are optional (`--genres`). If your genre metadata is inconsistent, leave them off; the tree gets unwieldy fast.

## Installation

lattice-music installs as a Python package, or compiles into a standalone binary (PyInstaller, `hatch run build-bin`).

**Option 1: pipx (recommended)**
```bash
pipx install lattice-music
# now you can run `lattice` globally
```

**Option 2: pip (virtual environment)**
```bash
pip install lattice-music
```

## Requirements

Runtime dependencies are `mutagen`, `tqdm`, and `vir-tui` 2.19.0 or newer (installed automatically). The integrity, transcode, preservation, and ReplayGain modes shell out to system tools:

- [`flac`](https://xiph.org/flac/): used by `--testFLAC` (preferred)
- [`ffmpeg`](https://ffmpeg.org/): used by `--testMP3`, `--testOpus`, `--testWAV`, `--testWMA`, `--testFLAC` fallback, `--flac2opus`, and `--manifest --decode-pcm`
- [`rsgain`](https://github.com/complexlogic/rsgain): used by `--verifyReplayGain` (scan-only) and `--replayGain` (writing)

```bash
# Fedora/RHEL
sudo dnf install flac ffmpeg-free rsgain
# Debian/Ubuntu (install rsgain from https://github.com/complexlogic/rsgain/releases)
sudo apt install flac ffmpeg
# macOS
brew install flac ffmpeg rsgain
# Windows
winget install flac ffmpeg rsgain
```

**Tests.** The suite is stdlib `unittest` (no extra dependencies): pure-helper unit tests plus integration tests that run the report modes, and the companion scripts, against a committed fixture library. Run it from the repo root:

```bash
python -m unittest discover
```

## Usage

lattice-music remembers your library location. On first run (TUI or CLI) it asks for your music library path and saves it to `~/.config/lattice/config.json`; after that, `--root` is optional. Repeat `--root` to scan several libraries together in one pass (see [Multi-root scanning](#multi-root-scanning)).

```bash
# Build a library tree with genre tags
lattice --library --output library.txt --genres

# Export library for AI/LLM recommendation prompts
lattice --ai-library --output library_ai.txt

# Generate per-genre library files (add --genres to label each album)
lattice --all-wings --output wings/

# Generate per-genre AI-friendly library files
lattice --ai-wings --output wings_ai/

# Library statistics (prints to screen, or --output for file)
lattice --stats
lattice --stats --output library_stats.txt

# Verify FLAC integrity (4 parallel workers)
lattice --testFLAC --output flac_errors.txt --workers 4

# Verify MP3s for decode errors
lattice --testMP3 --output mp3_errors.txt --workers 4

# Verify Opus files for decode errors
lattice --testOpus --output opus_errors.txt --workers 4

# Extract cover art (WRITES covers by default; --dry-run previews)
lattice --extractArt

# Preview art extraction without writing files
lattice --extractArt --dry-run

# Report directories missing cover art
lattice --missingArt --output missing_art.txt

# Where embedded art and the folder cover disagree (players pick silently)
lattice --auditArtMismatch --output art_mismatch.txt

# Find duplicates: exact, multi-format, similar-name, track-level
lattice --duplicates --output duplicates.txt

# Byte-level duplicate hunt: catches renamed and retagged copies
# (exact sha256, audio-stream sha256, head/tail 64KB sampling)
lattice --auditAudioDupes --output audio_dupes.txt

# Scan two libraries together (repeat --root); surfaces cross-library duplicates
lattice --duplicates --root ~/Music --root /mnt/usb/Albums --output duplicates.txt

# One screen over the whole library: every lens counted in one walk
lattice --health --output health_digest.txt

# Score every album out of 100: tags, ReplayGain, art, bitrate
lattice --healthScore --output health_score.txt

# Audit tags for missing metadata
lattice --auditTags --output tag_audit.txt

# Find obsolete and empty ID3 frames the taggers left behind (MP3)
lattice --auditJunkFrames --output junk_frames.txt

# Per-album consistency: mixed codecs, track gaps, year divergence
lattice --auditAlbums --output album_consistency.txt

# Audit ReplayGain coverage per album (add --verbose to also list fully-tagged albums)
lattice --auditReplayGain --output replaygain_audit.txt

# Verify the stored gains themselves: re-measure read-only with rsgain
# (verify a -14-targeted library with --target-lufs -14)
lattice --verifyReplayGain --output replaygain_verify.txt

# Check the library's playlists for entries the movers have orphaned
lattice --checkPlaylists --output playlist_check.txt

# Snapshot before a maintenance pass, diff after: the full change record
lattice --snapshot --output before.tsv
lattice --clean ~/Music --apply
lattice --diff before.tsv --output changes.txt

# Audit files that don't fit the layout: strays, loose tracks, hidden-dir
# audio, and non-audio junk in album folders
lattice --auditStrays --output stray_audit.txt

# Preview the clean write mode: merge fragmented album folders (writes nothing)
lattice --clean ~/Music

# Merge for real, plus the opt-in name and tag normalization passes
lattice --clean ~/Music --apply --normalize-names --normalize-filenames --normalize-tags

# Preview the APEv2 strip, then apply it
lattice --apestrip ~/Music
lattice --apestrip ~/Music --apply

# Preview the ReplayGain scan plan, then scan and write (requires rsgain)
lattice --replayGain ~/Music
lattice --replayGain ~/Music --apply --skip-tagged --threads 4

# Preview a genre rewrite on one album, then apply it
lattice --retag "~/Music/Kanye West/Yeezus" "Alternative Rap" "Industrial"
lattice --retag "~/Music/Kanye West/Yeezus" "Alternative Rap" --apply
```

## Write modes

Twelve surfaces write to your library (eleven are dry-run by default; `--genreTidy-build` writes its map file directly), and all are **dry-run by default**: without `--apply` they only preview, and every change is recorded to an append-only timestamped log (the folder-moving `--genreMap` records its moves to a manifest TSV instead).

- **`lattice --clean`** consolidates fragmented album folders (the same job as [`cleaner.py`](#cleanerpy)), then applies the opt-in passes you name: `--normalize-names` (rename folders at any depth), `--normalize-filenames` (rename track files), `--normalize-tags` (library-wide typographic tag normalization; on MP3s it writes ID3v2.3 plus a refreshed ID3v1), or `--all` for all three. On a genre-first library, pass `--layout '{genre}/{artist}/{album}'` so the tag pass reads the artist level correctly. Hidden directories are skipped. Matching a track artist to an artist folder preserves a distinct compilation album artist. The preview predicts the real run exactly; the log defaults to `<root>/cleanup.log`.
- **`lattice --apestrip`** strips stray APEv2 tags from MP3s (the same job as [`apestrip.py`](#apestrippy)). `--keep-metadata` migrates sole-source APE fields into ID3 first (genre is never migrated; ratings are reported, never written), and `--repair-malformed` also repairs malformed APE tags via verified atomic byte surgery. An ID3 save failure keeps the APEv2 source. Preview read failures exit 1, and apply JSON reports what the write pass committed. A real run prints the worklist and asks for confirmation (auto-skipped when stdin is not a TTY); the log defaults to `<root>/apestrip.log`.
- **`lattice --stripRatings`** deletes the sharer's rating tags from rips before they seed a star display anywhere (a library manager that imports ratings from tags, a player that reads POPM/RATING). Every source the library reader decodes goes, wherever it carries a nonzero value: POPM frames and rating TXXX frames plus the APEv2 `Rating` key on MP3s, Vorbis rating/score/stars keys on FLAC/OGG/Opus, rate/rating atoms on M4A, rating attributes on WMA. Zero-valued shells stay (a rating-0 POPM still carries the ripper's play count and shows no stars), the Explicit/Clean `rtng` advisory is not a rating and stays, and genre, comments, covers, and every non-rating tag are never touched. Because the strip set is the reader's own decode, a stripped file reads back rating-less. A real run prints the worklist and asks for confirmation (auto-skipped when stdin is not a TTY); the log defaults to `<root>/stripratings.log`. Point it at intake trees (a downloads folder, the `Unfiltered/` staging inbox); a hand-rated library's own rating tags are data, not noise, and the ritual only ever strips the staging inbox for exactly that reason. A `rating_protected_roots` list in the config makes `--apply` refuse a tree that overlaps a protected root. It also checks where individual audio symlinks point. The staging inbox inside a protected tree stays strippable.
- **`lattice --lyrics`** fetches synced lyrics from the open [LRCLIB](https://lrclib.net) API and writes them as same-basename `.lrc` sidecars beside your audio files; players and servers that read sidecar lyrics (Jellyfin 10.9+ among them) then carry the lyrics with the files, so a library that syncs to several machines takes its lyrics along. Matching is artist + title (+ album and duration) with a duration-windowed search fallback; instrumental and plain-only matches are reported, never written; tracks with a sidecar are skipped unless `--lyrics-force`. Interrupted HTTP responses are retried (a numeric Retry-After header is honored, capped at 60 s), a plain-only exact hit falls back to one search for a synced entry, remasters and featured artists get one normalized-query retry (primary artist, bracketed title suffixes stripped), a synced candidate whose final LRC timestamp overruns the track's duration is rejected, and an exhausted lookup is reported for that track while the batch continues. The preview runs the real lookups (read-only) so its hit/miss counts are honest; requests are paced with `--lyrics-sleep` on real lookups only (an already-sided track and an untagged file make no request and take no pause); the log defaults to `<root>/lyrics.log`.
- **`lattice --replayGain`** writes ReplayGain 2.0 tags (the same job as [`replaygain.py`](#replaygainpy)): one album gain plus album peak per album folder and a per-track gain plus peak, computed and written by [`rsgain`](https://github.com/complexlogic/rsgain) at the 89 dB / -18 LUFS reference. Album = one folder, rescanned as a whole so album gain is correct; `--skip-tagged` skips a fully-tagged album *as a unit* (half-skipping would compute album gain over a subset and corrupt it); `--target-lufs N` switches to a custom target (e.g. -14 for the streaming-loud range); `--threads N` parallelizes each scan. The preview lists every album and its current coverage without invoking rsgain; a real run requires rsgain on PATH and exits 2 without it. The log (with the values read back after each album) defaults to `<root>/replaygain.log`.
- **`lattice --retag DIR GENRE [GENRE...]`** overwrites the genre tag(s) on one album directory (the same job as [`retag.py`](#retagpy); quote multi-word genres). The package's one genre-write path: MP3 writes clear every spot a genre can hide (a stray APEv2 tag is deleted, a bare `TXXX:GENRE` frame removed, the ID3v1 genre byte refreshed) before one clean TCON is written, saved as ID3v2.3 plus a refreshed ID3v1; FLAC/Opus/OGG, M4A, and WMA get their native containers. `--strip-junk` strips junk ID3 frames instead (obsolete v2.3-era frames converted-or-dropped, empty text frames deleted) through the same classifier `--auditJunkFrames` reports with. The log defaults to `<dir>/retag.log`.
- **`lattice --genreTidy-apply`** retags every album whose genre disagrees with the artist-to-genre authority map (the same job as [`genre_tidy.py apply`](#genre_tidypy); `lattice --genreTidy-build` writes that map read-only). The map (`--map`, default `<root>/genre_map.tsv`) lists, per artist, every genre that artist is allowed to carry; the first is the fix target. Editing the map is the interface: remove a stray genre and its albums collapse to the canonical one, reorder to retarget, blank a line to skip the artist, and compilation album-artists are flagged EXCLUDED and never enforced. Every write goes through the package's one genre-write path (`--retag`'s writer), so a slash canonical like `Emo / Orgcore` writes back compliant. The preview writes the same log lines prefixed `[DRY]`; the log defaults to `<root>/genre_tidy.log`.
- **`lattice --genreMap`** restructures a flat `Artist/Album` library into `Genre/Artist/Album` (the same job as [`genre_foldermap.py`](#genre_foldermappy), the owner's most-run command). Each album folder moves under its dominant embedded genre tag, read through lattice's own scanner. Placement is gated by the genres your library already uses (an unknown genre is flagged, not given a new top-level folder, unless `--allow-new-genre`); `Unfiltered/Artist/Album` staging-inbox dumps file into the real taxonomy; `--only-genre` does a staged rollout; `--refile-mismatched` is the intended follow-up to a retag pass. Moves are `mv`-only on one filesystem (audio bytes are never read or rewritten), destinations are never overwritten, emptied source folders are pruned, and every performed move is appended to a manifest TSV (`<root>/genre_foldermap.manifest.tsv`) that `lattice --genreMap --revert <manifest> --apply` replays in reverse. Each move is recorded twice: a pending intent row flushed to disk (fsync included) before the rename, and a completed row after it succeeds, so a manifest that cannot take a record refuses the move outright instead of leaving a completed move with no undo. A revert reads the two paths alone: an unapplied intent is skipped, a completed-but-unrecorded move still restores from its intent, and rows whose source and destination both exist are never overwritten.
- **`lattice --embedArt`** embeds each album folder's cover image into the folder's audio files that carry no embedded art (the same job as [`slipcover.py`](#slipcoverpy); the bridge between the filesystem-cover and embedded-art worlds that players resolve differently). Files that already carry embedded art are never touched, and a folder with no art anywhere is reported in the preview. `--fetch` additionally downloads a cover for those bare folders: the Cover Art Archive first when the file carries a MusicBrainz release ID tag (its front image), else the iTunes Search API with a candidate artist/album match so an unrelated release's artwork is rejected. A download is accepted only after it validates (a real JPEG/PNG, at least `--min-art-res` on its short side, not severely non-square) and is committed atomically as `cover.jpg` before embedding. Requests and redirects use HTTPS, with an 8 MiB limit per response. A real run prints the worklist and asks for confirmation before fetching or writing; the log defaults to `<root>/embedart.log`.
- **`lattice --flac2opus`** converts FLAC files to same-stem Opus through `ffmpeg` (`--bitrate`, default 128k; `--workers` parallelizes the pool) and retires the sources (the same job as [`flac2opus.py`](#flac2opuspy)). Safety-first by construction: a folder that already carries a same-stem `.opus` is skipped outright (never overwritten, never deleted), every conversion stages to a unique exclusive same-directory temp file, verifies post-save duration, copied metadata coverage, and an independent `ffmpeg` decode pass, fsyncs and hashes the candidate, and publishes with an atomic no-clobber commit (refusing late destination collisions and unproven replace fallbacks). Before retiring a source FLAC, its exact pre-encode byte digest and regular-file identity are re-verified under the safe root boundary; a mismatch, foreign source, or interrupted commit fails closed and retains the FLAC. If source removal fails, both files are kept and the run reports an error. The FLAC's own `REPLAYGAIN_*` stamps are not copied (wrong reference for Opus; rescan with `--replayGain`). `--keep-flac` opts out of the delete. `--dest MIRROR` builds a portable Opus mirror instead of converting in place: the tree is mirrored 1:1 under the mirror root, the archival FLACs are never removed, an album folder's cover image rides along when the mirror folder lacks it, existing mirror files are skipped (`--refresh` stages and verifies before atomically replacing an unchanged stale mirror copy without pre-deleting it), `--where` targets matching albums album-granularly, and a mirror root inside the library refuses with exit 2. Requires ffmpeg (exit 2 without it); the log defaults to `<root>/flac2opus.log`.
- **`lattice --rerate`** reconciles DeaDBeeF and foobar2000 MP3 ratings (the same job as [`rerate.py`](#reratepy)). Both store stars in a POPM byte on different scales, so exactly two DeaDBeeF bytes read shifted in foobar (127 reads 2 vs 3 stars, 254 reads 4 vs 5); this rewrites exactly those two (to 64 and 196, the bytes both players agree on) and nothing else. foobar's canonical bytes, MusicBee's values, unrated files, and every non-MP3 are left alone, and the run is idempotent. The remap keys on the byte alone (no POPM email filter): check the preview for unexpected emails before applying to a library tagged by other software. The log defaults to `<root>/rerate.log`.

```bash
# Preview, then merge fragmented folders and run every normalization pass
lattice --clean ~/Music
lattice --clean ~/Music --apply --all

# Preview, then strip APEv2 tags
lattice --apestrip ~/Music
lattice --apestrip ~/Music --apply --keep-metadata

# Preview, then strip the sharer's rating tags from a fresh download batch
lattice --stripRatings ~/Music/Unfiltered
lattice --stripRatings ~/Music/Unfiltered --apply

# Preview the LRCLIB lookups, then write the .lrc sidecars
lattice --lyrics ~/Music
lattice --lyrics ~/Music --apply

# Preview the coverage plan, then scan and write (skipping already-tagged albums)
lattice --replayGain ~/Music
lattice --replayGain ~/Music --apply --skip-tagged

# Preview, then hard-set the genre on one album
lattice --retag "~/Music/Kanye West/Yeezus" "Alternative Rap"
lattice --retag "~/Music/Kanye West/Yeezus" "Alternative Rap" --apply

# Build the artist-to-genre authority map, then preview and apply it
lattice --genreTidy-build ~/Music
lattice --genreTidy-apply ~/Music
lattice --genreTidy-apply ~/Music --apply

# Preview the Genre/Artist/Album reorganization, apply it, undo it
lattice --genreMap ~/Music
lattice --genreMap ~/Music --apply --allow-new-genre
lattice --genreMap --revert ~/foldermap.manifest.tsv --apply
```

- **`lattice --ingest`** packages the [import circuit](#importing-new-music-the-circuit): one command runs the stripRatings stage over the staging inbox (`<root>/Unfiltered`, `--staging` to name a different top-level inbox; the ritual never rating-strips the filed library), then the genreMap stage, the apestrip stage, and the clean stage with every normalization pass (`--clean --all`), in that order, over one root. It sequences the package modes; it never re-implements them, so each stage keeps its own dry-run/apply contract and its own log, and the single-root refusal is respected across the sequence. Dry-run is the default (every stage only previews); `--apply` runs the stages behind per-stage confirmations (auto-proceeded when stdin is not a TTY, and skipped entirely under `--json` so the machine summary stays clean), then writes the post-state health digest (read at the layout the ritual itself built: Genre/Artist/Album after an applied genreMap stage), and with `--baseline before.tsv` also a diff report. The clean stage uses that same layout. The baseline must be a readable lattice snapshot before any stage runs. When present, the staging inbox must be a real directory immediately under the root. An empty staging name disables it. One top-level summary (`<root>/ingest_summary.txt`, or `--output`; `-` streams it to stdout) records each stage's exit and points into the per-stage logs, so the whole import is one record.

```bash
# Preview the whole ritual (writes nothing but plans and the summary)
lattice --ingest ~/Music

# Take a before-snapshot, apply the ritual, read the after-diff
lattice --snapshot --root ~/Music --output before.tsv
lattice --ingest ~/Music --apply --baseline before.tsv
```

The TUI exposes all of them under its Maintenance section (with `--embedArt` under Artwork), behind yes/no confirms (answering No to the apply question runs the preview instead).

### Write-mode reference contracts

**APEv2-to-ID3 migration (`--apestrip --keep-metadata`).** By default `--apestrip` deletes the APEv2 block and leaves ID3 untouched (reporting dropped APE `Genre` and `Rating`). Passing `--keep-metadata` migrates sole-source APE fields into ID3 before stripping:

| APE field | Migrates to |
|---|---|
| `Year` / `Date` | `TDRC` |
| `Title` / `Artist` / `Album` | `TIT2` / `TPE1` / `TALB` |
| `Album Artist` / `Band` | `TPE2` |
| `Track` / `Disc` | `TRCK` / `TPOS` |
| `Composer` / `Publisher` | `TCOM` / `TPUB` |
| `Comment` | `COMM` |
| `Cover Art (Front)` | `APIC` (front) |
| `Unsynced lyrics` | `USLT` |
| sort orders | `TSOP` / `TSO2` / `TSOT` / `TSOA` |
| anything else (MusicBrainz IDs, ISRC, barcode, ReplayGain, ...) | `TXXX:<key>` passthrough |

Genre is never migrated (ID3 stays authoritative) and ratings are never written (APE and ID3 POPM scales differ; use `--rerate` for MP3 POPM reconciliation). `--repair-malformed` excises structurally broken APEv2 blocks after verifying exact header/footer boundaries through an atomic temp-file swap.

**ReplayGain loudness targets (`--replayGain --target-lufs`).** The default target is the 89 dB / -18 LUFS ReplayGain 2.0 reference (`rsgain` easy mode; Opus writes `R128_*_GAIN` at -23 LUFS). Passing `--target-lufs N` switches to custom mode and writes `replaygain_*` tags across all formats:

| Target | ≈ dB | vs 89 dB |
|---|---|---|
| `-18` | 89 dB | standard (default) |
| `-16` | 91 dB | +2 dB, gentle |
| `-14` | 93 dB | +4 dB, streaming-loud (Spotify/YouTube range) |

**Artist-to-genre authority map (`--genreTidy-build` / `--genreTidy-apply`).** `--genreTidy-build` writes an editable tab-separated file (`<root>/genre_map.tsv`):

```
Artist<TAB>Canonical Genre<TAB>Allowed Secondary Genre<TAB>...
```

Every genre on the line is allowed; removing a stray genre makes `--genreTidy-apply` retag its albums to the first (canonical) genre on the line. Reordering changes the fix target; leaving only the artist skips them; compilations (`Various Artists` / `VA` / `Various`) are flagged `EXCLUDED` and never enforced. Re-running `--genreTidy-build` preserves hand edits and appends only newly discovered artists. A worked example ships at [`artist_genre_defaults.tsv`](artist_genre_defaults.tsv).

**Staging inbox and vocabulary gate (`--genreMap`).** A top-level `Unfiltered/` directory (`--staging NAME`, or `--staging ""` to disable) acts as a transparent inbox whose albums file into `Genre/Artist/Album` at the library root. Once any `Genre/Artist/Album` folders exist, placement is gated by that live genre vocabulary so typo tags are flagged rather than creating stray top-level directories (pass `--allow-new-genre` to lift the gate, `--only-genre` for staged rollouts, `--refile-mismatched` after retagging, and `--revert MANIFEST --apply` to replay the write-ahead manifest in reverse).

**Folder consolidation and normalization (`--clean`).** Moves are same-filesystem atomic renames (`mv` only, audio bytes untouched). Audio name collisions keep the fragment as `<stem>.from-fragment.<ext>` unless a full byte compare confirms an identical duplicate; cover collisions keep the higher-resolution image. Hidden directories are skipped, and `--normalize-tags` restamps artist/albumartist to canonical artist folders while preserving distinct compilation album-artist credits.

The deprecated launchers in `scripts/` keep their historical apply-by-default contracts for aliases and cron; see [Companion scripts](#companion-scripts).

## AI library export

The `--ai-library` mode generates a flat, pipe-delimited summary designed to fit inside an LLM context window for music recommendations:

```
Artist | Album | Genre | Rating | Tracks
--------------------------------------------------
Converge | Jane Doe | Metalcore | 4.8 | 12
Ólafur Arnalds | Found Songs | Neo-Classical | 5.0 | 7
```

**Rating** is the average across all rated tracks. **Tracks** is the number of audio files in the album directory. If you've culled 3-star-and-below tracks from disk, this is your survivor count. Paste the output into a prompt and ask for recommendations against your actual library.

## Genre wings

`--all-wings` groups albums by genre and writes one library tree file per genre into the output directory:

```bash
lattice --all-wings --root ~/Music --output wings/
```

Produces `Alternative_Rock_Library.txt`, `East_Coast_Rap_Library.txt`, and so on; untagged albums land in `Uncategorized_Library.txt`. Add `--genres` to label each album header.

## Multi-root scanning

`--root` is repeatable, so a single invocation can span more than one library:

```bash
lattice --duplicates --root ~/Music --root /mnt/usb/Albums --output duplicates.txt
```

Every mode aggregates across the roots: combined statistics, one merged library tree, genre wings that span both, and so on. A path passed twice is de-duped. The exception is the write modes: `--clean`, `--apestrip`, `--stripRatings`, `--embedArt`, `--flac2opus`, `--rerate`, `--lyrics`, `--replayGain`, `--genreTidy-*`, `--genreMap`, and `--ingest` operate on exactly one tree and refuse a multi-root list, and `--retag` is dir-scoped entirely (one album-directory positional, `--root` refused). The payoff for `--duplicates` is cross-library detection: an album that lives in both libraries is grouped as a single exact duplicate, and each entry is prefixed by its root's basename (`Music/…` vs `Albums/…`) so you can tell the copies apart.

To make several roots permanent, add a `library_roots` array to `~/.config/lattice/config.json`:

```json
{ "library_roots": ["/home/you/Music", "/mnt/usb/Albums"] }
```

The first-run prompt still saves only the single `library_root`, so a throwaway `--root` is never written to config.

## Library health digest

`--health` is the one-walk digest: instead of running six audits (six full
walks), it reads each file's tags once and feeds every lens, then prints one
screen of counts with a pointer to the full-report mode for each:

```
Tags:       32 file(s) with incomplete tags
      full report: lattice --auditTags
ReplayGain: 391 missing, 6 partial, 22 no album gain
      full report: lattice --auditReplayGain
...
```

The digest never invents its own rules: its tag lens is `--auditTags`'s
classifier, its ReplayGain buckets are the audit's, its strays are
`--auditStrays`'s, its scores are `--healthScore`'s, and its playlist check is
`--checkPlaylists`'s, so the digest and the audits cannot disagree. It always
exits 0 (the audits are the gates, not the digest); `--json` gives the same
digest as a document.

## Machine output (`--json`, `--output -`, `--fail-on-findings`)

Report modes print to stdout by default (`--output PATH` writes the report as a file; the multi-file wing exports keep their output directories). `--json` swaps in a machine-readable document instead: `--stats` and the tag-reading audits (`--auditTags`, `--auditAlbums`, `--auditBitrate`, `--auditReplayGain`, `--healthScore`, `--duplicates`) emit the uniform envelope `{"mode", "root", "findings", "payload"}` with counts and per-item verdicts, and the write modes except `--lyrics` and `--genreTidy-build` end with a JSON run summary (counts plus `dry_run: true/false`, so a pipeline can tell a preview from a commit). `--health` and `--ingest` carry their own JSON documents too. In JSON mode stdout carries nothing but the document: the human intro banners print in text mode only. `--output -` pipes any report to stdout, and `--fail-on-findings` makes the audits exit 1 when they have findings (the default stays 0), so a cron job or CI step can gate on a clean library:

```bash
# Machine-readable stats, piped
lattice --stats --json --output - | jq '.payload.total_files'

# Gate a CI job on tag completeness
lattice --auditTags --fail-on-findings --output - || echo "library has tag gaps"

# A write run that reports what it did as JSON
lattice --retag ~/Music/Album "Jazz" --apply --json | jq '.counts.updated'
```

## The `--where` selector

`--where 'expr'` reuses the smart-playlist rule engine (`rating`, `genre`,
`artist`, `album`, `title`, `duration`, `bitrate`; comparisons, `and`/`or`/`not`,
`in`) as a scan-time selector over every file's tags. There is no index and no
cache: the walk happens as always, and non-matching tracks simply don't reach
the report. A blank `--where` (an empty or whitespace-only argument, typically a
lost shell variable) refuses with exit 2 instead of silently matching
everything; omit the flag for an unrestricted selection.

- **Library exports** (`--library`, `--ai-library`, `--all-wings`, `--ai-wings`, `--exportDb`): only matching tracks are aggregated; an album with no matching tracks drops out of the export entirely.
- **`--stats`**: every figure describes the matching subset, and the header says so (`--where scoped: N of M files`).
- **Tag-reading audits** (`--auditTags`, `--auditAlbums`, `--auditBitrate`, `--auditReplayGain`, `--healthScore`, `--duplicates`): scoped to the matching tracks (audits with album-level lenses select an album when *any* of its tracks matches, and score it whole). Audits that never read tags (`--auditAudioDupes`, `--auditStrays`, `--auditJunkFrames`, the art audits) refuse `--where` rather than ignore it.
- **Write targeting** (`--genreTidy-build`, `--genreTidy-apply`, `--genreMap`, `--replayGain`, `--flac2opus`): album-granular. A rule matching **any** track of an album selects the **whole** album as a target; no mode ever writes a partial album. The folder-merging `--clean`, the file-scoped `--retag`, `--apestrip`, `--stripRatings`, `--embedArt`, `--rerate`, `--lyrics`, and the `--ingest` ritual do not take `--where`.

```bash
# Stats over the 4-star-and-up Jazz in the library
lattice --stats --where "rating >= 4 and genre == 'Jazz'"

# Wings for one genre only
lattice --all-wings --where "genre == 'Ambient'" --output wings_ambient/

# ReplayGain for the albums that still carry no rating tags at all,
# skipping the ones already fully tagged
lattice --replayGain --where "rating == 0" --apply --skip-tagged
```

## Integrity checks

The integrity modes (`--testFLAC`, `--testMP3`, `--testOpus`, `--testWAV`, `--testWMA`) decode every file and sort the results into four tiers rather than a flat pass/fail, because a decoder complaint is not by itself proof of damaged audio:

- **CORRUPT**: could not decode through, or a FLAC truncated before its declared length.
- **SUSPECT**: decoded to the end but the tool complained (these usually still play), or a FLAC with trailing data after a complete stream.
- **METADATA**: only tag/container parse warnings; the audio is fine.
- **OK**: clean decode.

CORRUPT and SUSPECT are always listed in the report; METADATA and OK are summarized and listed only with `--verbose`. The exit code is `1` only when something is CORRUPT, so a clean-but-chatty library still exits `0`; a scan with no decoder available (ffmpeg missing, or neither flac nor ffmpeg for FLAC) refuses with exit `2` rather than report unverified files as OK. FFmpeg is invoked with the demuxer forced from the file extension (so a large ID3v2 tag is never mis-read as a corrupt container) and with embedded cover art skipped.

All five integrity scans (FLAC, MP3, Opus, WAV, WMA) support `--resume` for large libraries: every run writes each verdict through to a transient `<output>.progress.json` beside the report as it goes, and a run interrupted with Ctrl-C leaves that state behind. Re-running with `--resume` reuses the recorded verdicts and decodes only the remaining files, producing the same full report either way; a scan that runs to completion deletes the state file. A stdout report (the default) anchors no state file, so a stdout run persists nothing and `--resume` without `--output` refuses with exit 2. A state recorded by a different verification tool (libFLAC vs ffmpeg) or different roots is discarded rather than trusted, and verdicts recorded for files that no longer exist, or whose size or mtime moved since they were recorded (a repaired or re-encoded file), do not ride the resume into the report.

## Library statistics

`--stats` reports file counts, total size and duration, a per-format breakdown, a bitrate summary, the rating distribution, top genres, and top artists. Prints to screen, or `--output` to save.

## Cover art extraction

`--extractArt` writes embedded art to `cover.jpg`, pulling from the highest-quality source in each directory (FLAC → Opus/OGG → M4A → MP3) and preferring the "Front Cover" picture type. It checks for existing covers case-insensitively (`cover`/`folder`/`front`/`album` in `.jpg`/`.jpeg`/`.png`), so it won't duplicate art. Each cover write is atomic. Write failures go to stderr and exit 1. Reads FLAC pictures, Opus/OGG `METADATA_BLOCK_PICTURE`, M4A `covr` atoms, and MP3 `APIC` frames.

## Color output

The status summary that each integrity mode prints is colorized: green for an all-clear, yellow for suspect counts, red for corrupt counts. Color appears only on an interactive terminal. It is suppressed inside the TUI, when output is piped or redirected, and when `NO_COLOR` is set, so report files and pipes stay clean.

## Supported formats

`.mp3` · `.flac` · `.ogg` · `.opus` · `.m4a` · `.wav` · `.wma` · `.aac`

## Architecture

lattice-music is a modular Python package under `src/lattice/`:

- `tags.py`: unified abstraction layer for format-agnostic metadata extraction (returns a `TagBundle` from a single `mutagen` open).
- `norm.py`: pure name/tag normalization rules (quote/dash folding, mojibake repair, tag deduplication); zero I/O, shared by the write modes.
- `modes/`: per-mode implementation of auditing and visualization logic (library, integrity, artwork, audit, stats, playlists) plus the write-mode modules (`clean`, `apestrip`, `lyrics`, `replaygain`, `retag`, `genretidy`, `foldermap`, `stripratings`, `transcode`, and the `ingest` sequencer).
- `cli.py` / `tui.py`: the argparse dispatch and the full-screen curses interface; both call the same mode functions.
- `help.py`: the two-level help registry (the categorized `--help` mode index and the per-mode `lattice help MODE` pages); the single home of CLI help text.
- `config.py`: default constants (output names, audio extensions, cover names), the tag-read worker count, and the persistent library root.
- `utils.py`: filesystem walk, progress-bar dispatch, subprocess helper, and layout parsing.
- `vfs.py`: the shared dry-run virtual filesystem the moving write modes plan against.

The filesystem is the source of truth: lattice-music walks the tree on every invocation and keeps no index or database.

## Help

`lattice --help` prints a categorized mode index (the grouping mirrors the TUI menu); `lattice help MODE` (or `--MODE --help`) prints a full page for one mode: what it does, its own options, the shared options that apply to it, and a worked example. An unknown topic exits 2. On a terminal the output is ANSI-colored with the same theme Python 3.14's argparse uses (plain when piped; `NO_COLOR` and `FORCE_COLOR` are honored). The full index and exit-code legend are checked in at [docs/help.md](docs/help.md), regenerated from the live parser with `just help-doc` and pinned to it by a test.

## Importing new music: the circuit

New albums stage in an inbox (`Unfiltered/` at the library root is the convention), and one command runs the whole circuit: `lattice --ingest ~/Music --apply` sequences the stripRatings, genreMap, apestrip, and clean stages with per-stage logs and one summary; see [Write modes](#write-modes).

Once processed, you can confidently merge these albums into your main library (`~/Music`). Over time, as your library grows, you may want to periodically maintain the entire tree by running the clean mode on the root:

```bash
lattice --clean ~/Music --all --apply
```

## Companion scripts

> **DEPRECATED since 6.7.0.** All nine `scripts/` helpers are thin launchers over the package write modes documented in [Write modes](#write-modes). Every launcher prints a deprecation warning on stderr, and `scripts/` retires once local aliases and cron jobs migrate to the `lattice --*` forms (no named retirement version).

| Launcher | Package mode | Launcher default vs package default |
|---|---|---|
| [`retag.py`](#retagpy) | `lattice --retag DIR GENRE...` | Applies by default (`--dry-run` previews; `--log` opts into logging) |
| [`genre_tidy.py`](#genre_tidypy) | `lattice --genreTidy-build` / `--genreTidy-apply` | `apply` applies by default (`--dry-run` previews) |
| [`rerate.py`](#reratepy) | `lattice --rerate ROOT` | Applies by default (`--dry-run` previews) |
| [`cleaner.py`](#cleanerpy) | `lattice --clean ROOT` | Applies by default (`--dry-run` previews) |
| [`genre_foldermap.py`](#genre_foldermappy) | `lattice --genreMap ROOT` | Dry-run by default in both script and package (`--apply` moves) |
| [`replaygain.py`](#replaygainpy) | `lattice --replayGain ROOT` | Applies by default (`--dry-run` previews; `--yes` skips prompt) |
| [`apestrip.py`](#apestrippy) | `lattice --apestrip ROOT` | Applies by default (`--dry-run` previews; `--yes` skips prompt) |
| [`slipcover.py`](#slipcoverpy) | `lattice --embedArt ROOT` | Applies by default (`--dry-run` previews; `--yes` skips prompt) |
| [`flac2opus.py`](#flac2opuspy) | `lattice --flac2opus ROOT` | Applies by default (`--dry-run` previews; `-y`/`--yes` skips prompt) |

All nine scripts modify files in place when applied (tags, rating bytes, cover art, audio transcoding, or folder layout). Preview with `--dry-run`, inspect the log, and migrate invocations to `lattice --*`.

### `retag.py`

Thin deprecated launcher over `lattice --retag` (see [Write modes](#write-modes)). Applies by default and logs only with `--log`.

```bash
./scripts/retag.py "~/Music/Kanye West/Yeezus" "Alternative Rap" "Industrial" --dry-run
./scripts/retag.py "~/Music/Kanye West/Yeezus" "Alternative Rap" "Industrial"
```

### `genre_tidy.py`

Thin deprecated launcher over `lattice --genreTidy-build` and `lattice --genreTidy-apply` (see [Write modes](#write-modes) and [Write-mode reference contracts](#write-mode-reference-contracts)). `build` is read-only; `apply` applies by default unless `--dry-run` is passed.

```bash
./scripts/genre_tidy.py build ~/Music
./scripts/genre_tidy.py apply ~/Music --dry-run
./scripts/genre_tidy.py apply ~/Music
```

### `rerate.py`

Thin deprecated launcher over `lattice --rerate` (see [Write modes](#write-modes)). Rewrites only DeaDBeeF's shifted MP3 POPM bytes (`127 -> 64`, `254 -> 196`), logging to `<root>/rerate.log`.

```bash
./scripts/rerate.py ~/Music --dry-run
./scripts/rerate.py ~/Music
```

### `cleaner.py`

Thin deprecated launcher over `lattice --clean` (see [Write modes](#write-modes) and [Write-mode reference contracts](#write-mode-reference-contracts)). Applies by default unless `--dry-run` is passed, logging to `<root>/cleanup.log`.

```bash
./scripts/cleaner.py ~/Music --dry-run --normalize-names --normalize-filenames --normalize-tags --layout '{genre}/{artist}/{album}'
./scripts/cleaner.py ~/Music
```

### `genre_foldermap.py`

Thin deprecated launcher over `lattice --genreMap` (see [Write modes](#write-modes) and [Write-mode reference contracts](#write-mode-reference-contracts)). Dry-run by default in both script and package; pass `--apply` to move and `--revert MANIFEST --apply` to undo.

```bash
./scripts/genre_foldermap.py ~/Music
./scripts/genre_foldermap.py ~/Music --only-genre "Comedy Rock" --apply
./scripts/genre_foldermap.py --revert ~/foldermap.manifest.tsv --apply
```

### `replaygain.py`

Thin deprecated launcher over `lattice --replayGain` (see [Write modes](#write-modes) and [Write-mode reference contracts](#write-mode-reference-contracts)). Requires `rsgain` on `PATH`; applies by default unless `--dry-run` is passed.

```bash
./scripts/replaygain.py ~/Music --dry-run
./scripts/replaygain.py ~/Music --skip-tagged --threads 4
./scripts/replaygain.py ~/Music --target-lufs -14
```

### `apestrip.py`

Thin deprecated launcher over `lattice --apestrip` (see [Write modes](#write-modes) and [Write-mode reference contracts](#write-mode-reference-contracts)). Applies by default unless `--dry-run` is passed, logging to `<root>/apestrip.log`.

```bash
./scripts/apestrip.py ~/Music --dry-run
./scripts/apestrip.py ~/Music --keep-metadata
```

### `slipcover.py`

Thin deprecated launcher over `lattice --embedArt` (see [Write modes](#write-modes); `--report` points at `lattice --missingArt`). Applies by default unless `--dry-run` is passed, logging to `<root>/embedart.log`.

```bash
./scripts/slipcover.py ~/Music --dry-run
./scripts/slipcover.py ~/Music --fetch
./scripts/slipcover.py ~/Music
```

### `flac2opus.py`

Thin deprecated launcher over `lattice --flac2opus` (see [Write modes](#write-modes)). Applies by default unless `--dry-run` is passed, carrying the same exclusive staging, post-save decode/metadata verification, atomic no-clobber commit, and source-digest retirement safety contract.

```bash
./scripts/flac2opus.py ~/Music --dry-run
./scripts/flac2opus.py ~/Music --bitrate 192
```


## Credits & Acknowledgements

lattice-music is built upon several excellent open-source libraries and tools:

- **[Mutagen](https://github.com/quodlibet/mutagen)**: Handles all audio metadata extraction and tagging logic.
- **[tqdm](https://github.com/tqdm/tqdm)**: Powers the extensible progress bars for library scanning and integrity checks.
- **[vir-tui](https://github.com/VirInvictus/vir-tui)**: The shared terminal-UI toolkit behind the interactive mode (menus, prompts, progress boxes, pager).
- **[FFmpeg](https://ffmpeg.org/)**: The heavy lifter for multi-format audio decoding and integrity verification.
- **[FLAC](https://xiph.org/flac/)**: Used for high-speed native FLAC verification.

## Support

If lattice-music's useful to you and you'd like to chip in:

- liberapay · [liberapay.com/bdkl](https://liberapay.com/bdkl/)
- bitcoin
  ```
  bc1qkge6zr45tzqfwfmvma2ylumt6mg7wlwmhr05yv
  ```

## On the site

The [lattice-music entry](https://virinvictus.github.io/codex/lattice/) in the Vir Invictus software catalogue.
