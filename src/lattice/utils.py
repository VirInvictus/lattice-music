import math
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager

import vir_tui

from lattice.config import (
    AUDIO_EXTENSIONS,
    COVER_NAMES,
    RE_CLEAN_PATTERNS,
    RE_CLEAN_PREFIX,
    get_tag_workers,
)

try:
    from tqdm import tqdm  # type: ignore[import-untyped]

    HAVE_TQDM = True
except ImportError:
    HAVE_TQDM = False


def in_session() -> bool:
    """True while a vir_tui interactive session owns the terminal. The
    retired hand-rolled IN_TUI flag: vir_tui's own session lifecycle is
    the single source (floor 2.5.0 ships session_screen())."""
    return vir_tui.session_screen() is not None


def _use_color() -> bool:
    """One color policy across the workspace: vir_tui.core's gate (NO_COLOR
    truthiness per no-color.org, TTY, live-curses awareness). Delegating
    keeps lattice's output identical to every other consumer's, so the
    VIR_TUI_THEME presets behave the same everywhere the installed vir-tui
    ships them."""
    return vir_tui.core._use_color()


def color(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _use_color() else text


def green(s: str) -> str:
    return color(s, "32")


def red(s: str) -> str:
    return color(s, "31")


def yellow(s: str) -> str:
    return color(s, "33")


def is_audio(filename: str) -> bool:
    """Check if a filename has a recognized audio extension."""
    return os.path.splitext(filename)[1].lower() in AUDIO_EXTENSIONS


def _reset_terminal() -> None:
    """Restore sane terminal state after subprocess runs.

    Subprocesses (flac, ffmpeg) in raw-bytes mode can corrupt the terminal's
    line discipline — most commonly turning off icrnl so Enter sends \\r
    (displayed as ^M) instead of \\n.  This resets to sane defaults.
    """
    if vir_tui.session_screen() is not None:
        # A live curses session owns the terminal state; stty sane here would
        # re-enable echo/canonical mode and break every later getch().
        return
    if not sys.stdin.isatty():
        return
    try:
        subprocess.run(["stty", "sane"], stdin=sys.stdin, check=False)
    except Exception:
        pass


def clean_song_name(filename: str) -> str:
    name_without_ext = os.path.splitext(filename)[0]
    name_without_ext = RE_CLEAN_PREFIX.sub("", name_without_ext)
    for pattern in RE_CLEAN_PATTERNS:
        match = pattern.match(name_without_ext.strip())
        if match:
            track_num = match.group(1).zfill(2)
            title = match.group(2).strip()
            return f"{track_num}. {title}"
    return name_without_ext.strip()


def normalize_rating(val) -> float | None:
    """Normalizes various rating scales (0-100, 0-255, 0-5) to a float 0-5.
    Negative values (and NaN, which fails every comparison) are not ratings:
    they refuse here instead of riding an elif tier."""
    try:
        val = float(val)
        if not val >= 0:
            return None
        if val <= 5:
            return val
        elif val <= 10:
            return val / 2.0
        elif val <= 100:
            return val / 20.0
        elif val <= 255:
            return (val / 255.0) * 5.0
    except ValueError, TypeError:
        pass
    return None


def _looks_numeric(val) -> bool:
    """Check if a value looks like a nonnegative number (int or float).
    Padded values (" 4 ") count; malformed strings ("1.2.3") do not, so a
    broken rating candidate falls through to the next one instead of
    aborting the fallback chain."""
    try:
        num = float(str(val).strip())
    except ValueError, TypeError:
        return False
    return math.isfinite(num) and num >= 0


def format_rating(rating: float | None) -> str:
    if rating is None:
        return ""
    full_stars = int(rating)
    half_star = rating - full_stars >= 0.5
    empty_stars = 5 - full_stars - (1 if half_star else 0)
    stars = "★" * full_stars
    if half_star:
        stars += "☆"
    stars += "☆" * empty_stars
    return f" [{stars} {rating:.1f}/5]"


def update_progress(current: int, total: int, prefix: str = "Progress") -> None:
    if total == 0:
        return
    percent = (current / total) * 100
    bar_length = 40
    filled_length = int(bar_length * current // total)
    bar = "█" * filled_length + "░" * (bar_length - filled_length)
    sys.stdout.write(f"\r{prefix}: |{bar}| {current}/{total} ({percent:.1f}%)")
    sys.stdout.flush()
    if current == total:
        print()


def as_roots(root) -> list[str]:
    """Normalize a single root (str) or a list of roots into a list of absolute
    paths. Lets every mode accept one root or several without changing callers."""
    roots = [root] if isinstance(root, (str, os.PathLike)) else list(root)
    return [os.path.abspath(os.path.expanduser(r)) for r in roots]


STDOUT_REPORT = "-"


def resolve_output(output: str | None) -> str:
    """The output path for a report: no --output (or an explicit '-') streams
    the report to stdout through open_report. That is the v6.5.0 report
    discipline, the help's own sentence made universal ("omit it to print to
    the terminal"): a read run defaults to no file at all, so nothing lands
    in the caller's cwd uninvited, and `--output PATH` is the only way a
    report becomes a file (the TUI prompts still prefill one). A path
    resolves to an absolute path, never abspath-ing the dash into a literal
    file named '-'."""
    if not output or output == "-":
        return "-"
    return os.path.abspath(output)


@contextmanager
def report_writer(output, *, quiet: bool = False, label: str = "Report"):
    """The shared report sink (v6.9.0, issue #57): resolve_output, parent
    creation, open_report, and the non-stdout footer in one place, so no
    writer can silently drop stdout under --quiet or mistype the newline.
    Yields (handle, resolved_path); the handle is stdout for "-" and None
    output, and quiet suppresses only the footer, never the report."""
    out_path = resolve_output(output)
    if out_path != STDOUT_REPORT:
        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open_report(out_path) as f:
        yield f, out_path
    if not quiet and out_path != STDOUT_REPORT:
        print(f"\n{label} written to: {out_path}")


def emit_report(
    output, report: str, *, quiet: bool = False, label: str = "Report"
) -> str:
    """Write a report that already exists as one string (stats' shape): the
    file branch through report_writer, the stdout branch unconditionally
    unless a vir_tui session owns the terminal (its redraws would fight the
    print). Returns the resolved path."""
    if resolve_output(output) != STDOUT_REPORT:
        with report_writer(output, quiet=quiet, label=label) as (f, out_path):
            f.write(report)
        return out_path
    if not in_session():
        print(report, end="")
    return STDOUT_REPORT


@contextmanager
def open_report(path: str):
    """Yield a text stream for a report: the file at `path`, or stdout when
    path is '-' (`--output -`), so a report pipes without a temp file."""
    if path == STDOUT_REPORT:
        yield sys.stdout
    else:
        with open(path, "w", encoding="utf-8") as f:
            yield f


def json_report(mode: str, roots: list[str], findings: int, payload) -> str:
    """The uniform machine-report envelope (--json): what ran, over what, how
    much it found, and the mode's own structured payload. Written where the
    .txt report would go (out path, or stdout with --output -)."""
    import json

    return (
        json.dumps(
            {"mode": mode, "root": roots, "findings": findings, "payload": payload},
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )


def json_summary(mode: str, root, dry_run: bool, counts: dict) -> str:
    """The write-run machine summary (--json): the mode, the single root it
    was pointed at, whether it committed or previewed, and the run's counters."""
    import json

    return (
        json.dumps(
            {
                "mode": mode,
                "root": str(root),
                "dry_run": dry_run,
                "counts": counts,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )


def iter_audio_dirs(root):
    """Walk one or more roots top-down, pruning hidden directories, yielding
    (root, dirpath, dirnames, filenames). The yielded root lets callers compute
    a display path relative to whichever root a file actually lives under."""
    for r in as_roots(root):
        for dirpath, dirs, files in os.walk(r):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            yield r, dirpath, dirs, files


def collect_audio_dirs(root) -> list[tuple[str, str, list[str]]]:
    """One walk collecting (root, dirpath, sorted_audio_files) for every
    directory carrying audio, so a caller that needs a file total before the
    work (a progress bar) can build it from the same walk instead of walking
    the tree twice."""
    collected: list[tuple[str, str, list[str]]] = []
    for r, dirpath, _dirs, files in iter_audio_dirs(root):
        audio = sorted(f for f in files if is_audio(f))
        if audio:
            collected.append((r, dirpath, audio))
    return collected


def relpath_under(path: str, root) -> str:
    """Display path relative to whichever root contains it. With a single root
    this is a plain relpath. With several roots the owning root's basename is
    prefixed, so an album living in two libraries renders distinguishably
    instead of as two identical relative paths."""
    roots = as_roots(root)
    for r in roots:
        # r may already end with a separator (a root of "/"), so build the
        # prefix instead of always appending os.sep.
        prefix = r if r.endswith(os.sep) else r + os.sep
        if path == r or path.startswith(prefix):
            rel = os.path.relpath(path, r)
            if len(roots) > 1:
                return os.path.join(os.path.basename(r.rstrip(os.sep)), rel)
            return rel
    return path


def count_audio_files(root) -> int:
    total = 0
    for _r, _dp, _dirs, files in iter_audio_dirs(root):
        total += sum(1 for f in files if is_audio(f))
    return total


def default_tag_workers() -> int:
    """Thread count for tag reads, from config.get_tag_workers (serial unless
    the user opts in). Tag parsing is NOT the I/O-bound job it looks like:
    mutagen decodes in Python, so the GIL is held for everything but the open,
    and a pool measured 1.4-1.5x slower than serial on local storage. See
    config.DEFAULT_TAG_WORKERS for when raising it pays off."""
    return get_tag_workers()


def map_concurrent(fn, paths, pbar=None, workers: int | None = None) -> dict:
    """Apply `fn` to each path concurrently, returning {path: fn(path)}. Read
    order is non-deterministic, so callers must group/sort their own output.
    `pbar.update(1)` is called as each path completes."""
    paths = list(paths)
    n = workers or default_tag_workers()
    result: dict = {}
    if n <= 1 or len(paths) <= 1:
        for p in paths:
            result[p] = fn(p)
            if pbar is not None:
                pbar.update(1)
        return result

    with ThreadPoolExecutor(max_workers=n) as ex:
        futures = {ex.submit(fn, p): p for p in paths}
        for fut in as_completed(futures):
            result[futures[fut]] = fut.result()
            if pbar is not None:
                pbar.update(1)
    return result


def read_tags_concurrent(paths, pbar=None, workers: int | None = None) -> dict:
    """Read a TagBundle for each path, concurrently, returning {path: TagBundle}.

    get_all_tags is imported lazily here: tags.py imports from utils, so a
    top-level import would be circular."""
    from lattice.tags import get_all_tags

    return map_concurrent(get_all_tags, paths, pbar=pbar, workers=workers)


def _decode_bytes(b: bytes) -> str:
    for enc in ("utf-8", "mbcs", "latin-1"):
        try:
            return b.decode(enc, errors="strict")
        except UnicodeDecodeError, LookupError:
            continue
    return b.decode("latin-1", errors="replace")


def run_proc(args: list[str]) -> tuple[int, str, str]:
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("LANG", "C.UTF-8")
    proc = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=False,
        env=env,
    )
    try:
        out_b, err_b = proc.communicate()
    except KeyboardInterrupt:
        try:
            proc.kill()
        finally:
            proc.wait()
        raise
    return proc.returncode, _decode_bytes(out_b).strip(), _decode_bytes(err_b).strip()


def has_tool(name: str) -> bool:
    return shutil.which(name) is not None


def _find_cover_file(directory: str) -> str | None:
    """Path of the first cover-art file in `directory` (case-insensitive match
    against COVER_NAMES), or None. Sorted, so a directory carrying more than one
    cover name always yields the same pick."""
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return None
    for name in names:
        if name.lower() in COVER_NAMES:
            return os.path.join(directory, name)
    return None


def _has_cover_file(directory: str) -> bool:
    """Case-insensitive check for existing cover art files in a directory."""
    return _find_cover_file(directory) is not None


def parse_layout(rel_path: str, layout: str) -> dict:
    """Extract metadata from a relative path based on a layout pattern like {artist}/{album}"""
    # A file directly at the root has dirname "", which split()s to [""] —
    # filter it out so no layout slot is filled with a present-but-empty
    # string that would defeat callers' .get(key, fallback) defaults.
    parts = [p for p in os.path.dirname(rel_path).split(os.sep) if p]
    layout_parts = [p for p in layout.replace("\\", "/").split("/") if p]
    result = {}
    for i, l_part in enumerate(layout_parts):
        if i < len(parts):
            key = l_part.strip("{}").lower()
            result[key] = parts[i]
    return result


class _FallbackProgress:
    """Simple progress line used when tqdm is missing or the run is quiet."""

    __slots__ = ("_current", "_desc", "_quiet", "_total")

    def __init__(self, total: int, desc: str, quiet: bool):
        self._current = 0
        self._total = total
        self._desc = desc
        self._quiet = quiet

    def update(self, n: int = 1) -> None:
        self._current += n
        if not self._quiet:
            update_progress(self._current, self._total, self._desc)

    def close(self) -> None:
        pass


def _make_pbar(total: int, desc: str, quiet: bool):
    """Create a progress bar — tqdm if available, else a simple fallback."""
    if in_session():
        return vir_tui.progress_box(total, desc)
    if HAVE_TQDM and not quiet:
        return tqdm(total=total, unit="file", desc=desc, dynamic_ncols=True)
    return _FallbackProgress(total, desc, quiet)
