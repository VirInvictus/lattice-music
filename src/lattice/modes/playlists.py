import ast
import operator
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from lattice.tags import get_all_tags
from lattice.utils import (
    STDOUT_REPORT,
    _make_pbar,
    as_roots,
    collect_audio_dirs,
    open_report,
    parse_layout,
    relpath_under,
    resolve_output,
)

# =====================================
# Mode: Playlist generation (.m3u)
# =====================================


# Smart-playlist rules are evaluated by walking a whitelisted AST, never by
# eval(). eval with `{"__builtins__": {}}` is NOT a sandbox — a rule like
# `genre.__class__.__mro__[-1].__subclasses__()` escapes it to arbitrary code.
# Here only comparisons, boolean/arithmetic operators, the exposed field names,
# and literal constants are allowed; attribute access, calls, and subscripts
# raise, so a rule can read the fields and nothing else.
_CMP_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}
_BIN_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
}
_UNARY_OPS: dict[type, Callable[[Any], Any]] = {
    ast.Not: operator.not_,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


# Whitelisted pure helpers for the rule language (issue #53, Option A): the
# ONLY ast.Call forms a rule may use. Each is side-effect-free and case- or
# pattern-oriented; an invalid regex fails validate_rule up front (exit 2),
# never per track.
def _icontains(needle: str, haystack: str) -> bool:
    return str(needle).casefold() in str(haystack).casefold()


def _ieq(a: str, b: str) -> bool:
    return str(a).casefold() == str(b).casefold()


def _matches(pattern: str, text: str) -> bool:
    return re.search(str(pattern), str(text)) is not None


_SAFE_FUNCS: dict[str, Callable[..., bool]] = {
    "icontains": _icontains,
    "ieq": _ieq,
    "matches": _matches,
}


class RuleError(Exception):
    """A rule referenced an unknown field or used an unsupported construct."""


def _eval_node(node: ast.AST, names: dict):
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, names)
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            return all(_eval_node(v, names) for v in node.values)
        return any(_eval_node(v, names) for v in node.values)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_eval_node(node.operand, names))
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        return _BIN_OPS[type(node.op)](
            _eval_node(node.left, names), _eval_node(node.right, names)
        )
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, names)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            if type(op) not in _CMP_OPS:
                raise RuleError(f"operator {type(op).__name__} not allowed")
            right = _eval_node(comparator, names)
            if not _CMP_OPS[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.Name):
        if node.id in names:
            return names[node.id]
        raise RuleError(f"unknown field '{node.id}'")
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _SAFE_FUNCS:
            raise RuleError("only icontains, ieq, and matches may be called")
        if node.keywords:
            raise RuleError("helper calls take positional arguments only")
        args = [_eval_node(a, names) for a in node.args]
        return _SAFE_FUNCS[node.func.id](*args)
    raise RuleError(f"unsupported expression: {type(node).__name__}")


# SQL-style AND/OR are folded to Python's and/or, but only outside quoted
# strings — a plain str.replace would corrupt a literal like 'Drum AND Bass'.
# re.split with a capturing group keeps the quoted segments at odd indices.
# Backslash-escaped quotes stay inside the segment ('O\'Brien AND Co' must
# not split at the escaped quote and expose its AND to the rewrite).
_QUOTED_SEGMENT = re.compile(r"('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\")")
_SQL_AND = re.compile(r"\bAND\b")
_SQL_OR = re.compile(r"\bOR\b")


def _pythonize_rule(rule: str) -> str:
    parts = _QUOTED_SEGMENT.split(rule)
    for i in range(0, len(parts), 2):
        parts[i] = _SQL_OR.sub("or", _SQL_AND.sub("and", parts[i]))
    return "".join(parts)


# Node types the rule grammar allows, checked statically before the dummy
# evaluation: that evaluation short-circuits and/or, so an invalid field or
# construct in the unevaluated branch used to validate clean and fail per
# track during the walk instead.
_ALLOWED_NODES = (
    ast.Expression,
    ast.BoolOp,
    ast.UnaryOp,
    ast.BinOp,
    ast.Compare,
    ast.Name,
    ast.Constant,
    ast.Load,
    ast.And,
    ast.Or,
    ast.Call,
)


def _structural_error(tree: ast.AST, names: dict) -> str | None:
    """Static pass over every node: unknown fields and unsupported node
    types refuse up front, whatever branch the dummy values would take."""
    call_funcs = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            if node.id in call_funcs:
                if node.id not in _SAFE_FUNCS:
                    return "only icontains, ieq, and matches may be called"
                continue
            if node.id not in names:
                return f"unknown field '{node.id}'"
            continue
        if (
            isinstance(node, _ALLOWED_NODES)
            or type(node) in _UNARY_OPS
            or type(node) in _BIN_OPS
            or type(node) in _CMP_OPS
        ):
            continue
        return f"unsupported expression: {type(node).__name__}"
    return None


def _regex_error(tree: ast.AST) -> str | None:
    """Compile every matches() pattern at validation time: a bad regex is a
    usage error with exit 2, not a per-track failure."""
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "matches"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            try:
                re.compile(node.args[0].value)
            except re.error as e:
                return f"invalid regex {node.args[0].value!r}: {e}"
    return None


def validate_rule(rule: str) -> str | None:
    """One-shot check of a smart rule against dummy metadata, so a rule that
    can never evaluate (syntax error, unknown field, type mismatch) is one
    error before the walk instead of one stderr line per track. Returns the
    error message, or None when the rule is usable."""
    if not rule or not rule.strip():
        return None
    names = {
        "rating": 0.0,
        "genre": "",
        "artist": "",
        "album": "",
        "title": "",
        "duration": 0.0,
        "bitrate": 0,
        "year": 0,
        "trackno": 0,
    }
    try:
        tree = ast.parse(_pythonize_rule(rule), mode="eval")
    except Exception as e:
        return str(e)
    structural = _structural_error(tree, names)
    if structural is not None:
        return structural
    regex_error = _regex_error(tree)
    if regex_error is not None:
        return regex_error
    try:
        _eval_node(tree, names)
    except ZeroDivisionError:
        # Dividing by the dummy zeros is a data-dependent outcome, not a
        # structural error: `bitrate / duration > 200` is a valid rule (real
        # tracks never carry duration 0; a per-track failure still reports).
        return None
    except Exception as e:
        return str(e)
    return None


def _layout_for(t, roots: list[str], layout: str) -> dict:
    """The layout slots for one track, derived from its path relative to the
    containing scan root: the fallback that lets `artist == 'Cursive'` match
    an untagged file under Artist/Album. A bare bundle (no path) evaluates
    on tags alone."""
    path = getattr(t, "path", None)
    if not path:
        return {}
    for r in roots:
        prefix = os.path.abspath(r).rstrip(os.sep) + os.sep
        if os.path.abspath(path).startswith(prefix):
            return parse_layout(
                os.path.relpath(os.path.abspath(path), os.path.abspath(r)), layout
            )
    return {}


def compile_where(
    rule: str, *, layout: str | None = None, roots: list[str] | None = None
):
    """Compile a --where rule into a TagBundle predicate, sharing the playlist
    rule engine's grammar and AST walker (one rule language in the package).

    The AST is parsed here, once, not per track: a --where-scoped walk used
    to re-run the regex split and ast.parse for every file on the library.
    With `layout` and `roots`, a missing tag falls back to its path slot
    (the same fallback --playlist rules have always had via
    parse_layout(rel_path, layout); --where used to evaluate with no parsed
    layout at all and miss untagged files the playlist matched).

    Raises RuleError with the validate_rule message when the rule can never
    evaluate; callers turn that into their own usage error."""
    err = validate_rule(rule)
    if err is not None:
        raise RuleError(err)

    if not rule or not rule.strip():
        return lambda t: True

    tree = ast.parse(_pythonize_rule(rule), mode="eval")

    if layout and roots:

        def pred(t) -> bool:
            return _evaluate_tree(tree, t, _layout_for(t, roots, layout))

    else:

        def pred(t) -> bool:
            return _evaluate_tree(tree, t, {})

    return pred


def _rule_names(t, parsed_layout: dict) -> dict:
    """The field namespace a rule evaluates against for one track."""
    return {
        "rating": t.rating or 0.0,
        "genre": t.genre or "",
        "artist": t.artist or parsed_layout.get("artist", ""),
        "album": t.album or parsed_layout.get("album", ""),
        "title": t.title or parsed_layout.get("title", ""),
        "duration": t.duration_s or 0.0,
        "bitrate": t.bitrate_kbps or 0,
        "year": t.year or 0,
        "trackno": t.trackno or 0,
    }


def _evaluate_tree(tree, t, parsed_layout: dict) -> bool:
    """Evaluate a parsed rule AST against one track's metadata (the restricted
    walker in _eval_node, never eval())."""
    try:
        return bool(_eval_node(tree, _rule_names(t, parsed_layout)))
    except Exception as e:
        print(f"Error evaluating rule: {e}", file=sys.stderr)
        return False


def _evaluate_rule(rule: str, t, parsed_layout: dict) -> bool:
    """Evaluate a dynamic smart playlist rule against a track's metadata, using
    a restricted AST walker (see _eval_node) rather than eval()."""
    if not rule or not rule.strip():
        return True

    try:
        # Accept SQL-style AND/OR as a convenience for Python's and/or.
        tree = ast.parse(_pythonize_rule(rule), mode="eval")
    except Exception as e:
        print(f"Error evaluating rule '{rule}': {e}", file=sys.stderr)
        return False
    return _evaluate_tree(tree, t, parsed_layout)


def generate_playlist(
    root_dir: str | list[str],
    output_file: str,
    rule: str,
    layout: str = "{artist}/{album}",
    quiet: bool = False,
) -> int:
    """Generate an .m3u playlist based on a smart rule filter."""
    rule_error = validate_rule(rule)
    if rule_error is not None:
        # a rule typo is a usage error, not a findings run: exit 2 like the
        # other malformed-input refusals
        print(f"Invalid rule '{rule}': {rule_error}", file=sys.stderr)
        return 2

    roots = as_roots(root_dir)
    # One walk serves both the total and the scan (and the rule parses once,
    # not per track: a 50k-file library used to run the regex split and
    # ast.parse 50,000 times).
    audio_dirs = collect_audio_dirs(roots)
    total_files = sum(len(audio) for _r, _d, audio in audio_dirs)

    if total_files == 0:
        if not quiet:
            print(f"No audio files found under: {', '.join(roots)}")
        return 0

    if not quiet:
        print(f"Scanning {total_files} files for playlist generation...")

    pbar = _make_pbar(total_files, "Building playlist", quiet)

    playlist_entries: list[str] = []

    tree = (
        None
        if not rule or not rule.strip()
        else ast.parse(_pythonize_rule(rule), mode="eval")
    )

    for src_root, dirpath, audio in audio_dirs:
        # Read serially, like _scan_album_dirs: a thread pool here measured
        # worse, not better (mutagen's parsing holds the GIL, so only the file
        # opens overlap and the per-task handoff dominates).
        for f in audio:
            filepath = os.path.join(dirpath, f)
            rel_path = os.path.relpath(filepath, src_root)
            parsed = parse_layout(rel_path, layout)
            t = get_all_tags(filepath)

            matched = True if tree is None else _evaluate_tree(tree, t, parsed)
            if matched:
                # For .m3u, we can write #EXTINF if we have duration and title
                duration = int(t.duration_s) if t.duration_s else -1
                artist = t.artist or parsed.get("artist", "Unknown")
                title = t.title or f
                display = f"{artist} - {title}" if artist != "Unknown" else title

                playlist_entries.append(f"#EXTINF:{duration},{display}")
                # Use absolute paths for the playlist
                playlist_entries.append(filepath)

            pbar.update(1)

    pbar.close()

    if not playlist_entries:
        if not quiet:
            print(f"No tracks matched the rule: {rule}")
        return 0

    out_path = resolve_output(output_file)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    try:
        with open_report(out_path) as f:
            f.write("#EXTM3U\n")
            f.writelines(f"{entry}\n" for entry in playlist_entries)
    except OSError as e:
        print(f"Failed to write playlist: {e}", file=sys.stderr)
        return 1

    if not quiet:
        track_count = len(playlist_entries) // 2
        print(f"\nWrote playlist with {track_count} tracks to: {out_path}")

    return 0


# =====================================
# Mode: Playlist check
# =====================================

PLAYLIST_EXTENSIONS = (".m3u", ".m3u8")


def _find_playlists(roots: list[str]) -> list[Path]:
    """Every .m3u/.m3u8 under the roots (or a single playlist passed as a
    root), walked sorted with hidden directories pruned like the audio walk."""
    out: list[Path] = []
    for r in roots:
        p = Path(r)
        if p.is_file():
            if p.suffix.lower() in PLAYLIST_EXTENSIONS:
                out.append(p)
            continue
        for dirpath, dirs, files in os.walk(r):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for fn in sorted(files):
                if os.path.splitext(fn)[1].lower() in PLAYLIST_EXTENSIONS:
                    out.append(Path(dirpath) / fn)
    return out


def check_playlist(path: Path) -> tuple[bool, int, int, list[tuple[int, str]]]:
    """One playlist -> (has_extm3u, n_entries, n_missing, [(line_no, detail)]).
    Comment and directive lines (#) are skipped; every other non-blank line is
    an entry, resolved against the playlist's own directory so hand-made
    relative playlists check the same as the absolute ones --playlist writes.
    Missing detection is os.path.exists, nothing more: a path that exists but
    is unreadable is not this mode's finding."""
    has_header = False
    entries = 0
    missing: list[tuple[int, str]] = []
    try:
        # utf-8-sig: Windows players (foobar2000) write playlists with a BOM;
        # strict utf-8 left it on line 1, so #EXTM3U failed header detection
        # and the BOM'd line itself was reported as a missing track.
        with path.open(encoding="utf-8-sig", errors="replace") as f:
            for line_no, raw in enumerate(f, 1):
                line = raw.strip()
                if not line:
                    continue
                if line.startswith("#"):
                    if line.upper().startswith("#EXTM3U"):
                        has_header = True
                    continue
                entries += 1
                target = Path(line)
                if not target.is_absolute():
                    target = (path.parent / target).resolve()
                if not os.path.exists(target):
                    missing.append((line_no, str(target)))
    except OSError as e:
        missing.append((0, f"unreadable playlist: {e}"))
    return has_header, entries, len(missing), missing


def run_check_playlists(
    root: str | list[str],
    output: str,
    *,
    verbose: bool = False,
    quiet: bool = False,
) -> int:
    """Verify the library's playlists against the filesystem. --playlist
    writes absolute-path .m3us that the movers (clean, genre_foldermap,
    flac2opus) routinely orphan; this walks the roots for playlists and
    reports, per playlist, the entries whose target no longer exists plus a
    missing #EXTM3U header. Read-only; --verbose also lists the clean ones."""
    roots = as_roots(root)
    playlists = _find_playlists(roots)

    if not quiet:
        print(f"Checking playlists under: {', '.join(roots)}")

    results: list[tuple[Path, bool, int, int, list[tuple[int, str]]]] = []
    for p in playlists:
        has_header, n_entries, n_missing, missing = check_playlist(p)
        results.append((p, has_header, n_entries, n_missing, missing))

    n_entries = sum(r[2] for r in results)
    n_missing = sum(r[3] for r in results)
    n_noheader = sum(1 for r in results if not r[1] and r[2] + r[3] > 0)
    dirty = [r for r in results if r[3] or (not r[1] and r[2] + r[3] > 0)]

    out_path = resolve_output(output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    with open_report(out_path) as f:
        f.write("PLAYLIST CHECK REPORT\n")
        f.write(f"Root: {', '.join(roots)}\n")
        f.write(
            f"Playlists: {len(playlists)}   Entries: {n_entries}   "
            f"Missing targets: {n_missing}   Without #EXTM3U: {n_noheader}\n"
        )
        f.write("=" * 64 + "\n\n")

        if not results:
            f.write("No .m3u/.m3u8 playlists found under the root(s).\n\n")
        for p, has_header, n_entries_p, n_missing_p, missing in dirty:
            f.write(
                f"{relpath_under(str(p), roots)} ({n_missing_p} of {n_entries_p} missing)\n"
            )
            if not has_header:
                f.write("    no #EXTM3U header line\n")
            for line_no, detail in missing:
                where = f"line {line_no}: " if line_no else ""
                f.write(f"    {where}{detail}\n")
            f.write("\n")
        clean = [r for r in results if r not in dirty]
        if verbose:
            f.write(f"CLEAN ({len(clean)})\n")
            f.write("-" * 40 + "\n")
            for p, _h, n_entries_p, n_missing_p, _m in clean:
                f.write(f"  {relpath_under(str(p), roots)} ({n_entries_p} entries)\n")
            f.write("\n")

    if not quiet:
        print(f"\nChecked {len(playlists)} playlist(s), {n_entries} entries.")
        print(f"  Missing targets: {n_missing}")
        print(f"  Without #EXTM3U: {n_noheader}")
        if out_path != STDOUT_REPORT:
            print(f"Results written to: {out_path}")

    return 0
