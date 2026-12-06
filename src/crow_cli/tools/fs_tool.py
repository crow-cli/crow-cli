"""fs — read, glob, search, ast, rewrite, sub: the filesystem, Python-shaped.

Modes:
- ``read``    — one file as a line-numbered window (offset/limit). The old
  MCP read tool's contract, ported here rather than imported: crow_cli.mcp
  is pared to execute in the endgame, and this is the part that survives.
- ``glob``    — gitignore-style pattern -> matching FILES under a root.
- ``search``  — regex -> structured matches (path, line, text) under a root.
- ``ast``     — structural search (ast-grep patterns: ``os.path.join($A,
  $B)``, ``def $F($$$ARGS): $$$BODY``) -> the same SearchResult shape.
- ``rewrite`` — the same pattern plus a ``rewrite=`` string with the
  pattern's own metavariables -> every matching file rewritten.
- ``sub``     — regex plus a Python replacement template -> every matching
  text file rewritten.

search/ast and sub/rewrite are a 2x2 — find or replace, by regex or by
syntax — and ``sub`` is the quadrant that was missing: without it, renaming
an env var across every ``.toml`` in a tree was impossible, because ``edit``
is one file and needs an exact string and ``rewrite`` needs a grammar, and
toml/sql/ini/vue/svelte/zig/r/erlang/qml have none. Both replace modes take
``dry_run=``, which plans every file and reports what would change without
writing: same code path, write skipped.

glob, search, ast, rewrite and sub all walk with ripgrep, which is why they
get real gitignore semantics for free (nested .gitignore, .git/info/exclude,
hidden files skipped) instead of a reimplementation: one engine, every mode
that touches a tree. It is an external binary — absent, fs raises rather
than degrading. ast-grep is imported lazily, so a kernel that never parses
a tree never loads the native extension.

A replace does NOT carry N files in one payload: each changed file goes
through write(), so each is its own subtool row and its own diff on the
client, and crow.db holds every preimage. The operation's own row is the
summary — pattern, rewrite string, counts.

Images are refused politely: reading a png as text is never what the caller
meant, and vision.file(path) is.
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import json
import os
import re
import shutil
import signal
import tempfile
from pathlib import Path

from crow_cli.mcp.editor.main import _resolve_path

from .register import subtool
from .results import (
    EditResult,
    FileResult,
    FsError,
    GlobResult,
    RewriteResult,
    SearchMatch,
    SearchResult,
)

_MAX_LINE_LENGTH = 2000
_BINARY_CHECK_SIZE = 8192
_MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB

# The modes that change files — the only ones dry_run= means anything for.

# Per-mode caps when the caller passes no limit: lines, files, matches.
_DEFAULT_LIMIT = {"read": 2000, "glob": 500, "search": 200}

_IMAGE_EXTS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".bmp",
    ".webp",
    ".gif",
    ".ico",
    ".tif",
    ".tiff",
}

# Excluded from every glob and search even when .gitignore does not: a
# kernel's own venv and caches are noise, never the answer.
_ALWAYS_EXCLUDE = (".git", ".venv", "__pycache__", "node_modules")

_RG_TIMEOUT = 60.0

# A structural match can span lines (a whole function); the rendered line
# collapses whitespace and caps, so one match is one line of output.
_MATCH_TEXT_MAX = 160

# ast-grep's bundled grammars, by extension. This map is also the language
# VALIDATOR: an unsupported language makes the native binding PANIC (a
# pyo3 PanicException, which is a BaseException — it would sail straight
# through an `except Exception`), so nothing reaches SgRoot unless it is a
# value in here. sql, toml, zig, r, vue and svelte are notably absent.
_LANG_BY_EXT = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "jsx",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".rs": "rust",
    ".go": "go",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".hxx": "cpp",
    ".cs": "csharp",
    ".java": "java",
    ".rb": "ruby",
    ".html": "html",
    ".htm": "html",
    ".css": "css",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".md": "markdown",
    ".sh": "bash",
    ".bash": "bash",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".swift": "swift",
    ".php": "php",
    ".lua": "lua",
    ".scala": "scala",
    ".ex": "elixir",
    ".exs": "elixir",
    ".hs": "haskell",
    ".dart": "dart",
    ".nix": "nix",
    ".sol": "solidity",
}

_LANGS = sorted(set(_LANG_BY_EXT.values()))

# $$$MULTI before $SINGLE, or the tail of a multi-metavar matches first.
_METAVAR = re.compile(r"\$\$\$\w+|\$\w+")


def _cap(limit: int | None, mode: str) -> int:
    """The per-mode cap. A limit is a COUNT, not a slice end: negative would
    silently drop lines off the tail (read) or empty the result while still
    claiming truncated (glob/search), so it is refused rather than clamped."""
    if limit is None:
        return _DEFAULT_LIMIT[mode]
    limit = int(limit)
    if limit < 0:
        raise FsError(f"limit must be >= 0, got {limit}")
    return limit


def _is_binary(path) -> bool:
    """Ported from crow_cli.mcp.read.main: NUL byte, undecodable, or a
    third-plus control characters in the first 8KB."""
    try:
        with open(path, "rb") as f:
            chunk = f.read(_BINARY_CHECK_SIZE)
    except OSError:
        return False
    if not chunk:
        return False
    if b"\x00" in chunk:
        return True
    try:
        text = chunk.decode("utf-8")
    except UnicodeDecodeError:
        return True
    if "\ufffd" in text:
        return True
    control = sum(1 for c in text if ord(c) < 9 or (13 < ord(c) < 32))
    return control / len(text) > 0.3


def _number(lines: list[str], offset: int, total: int) -> str:
    """Line-numbered window (1-indexed, box-drawing separator — the read tool's
    format, so a model that has read files before reads this the same way),
    plus the paging notice when the file was cut. An empty window gets no
    notice: "showing lines 1-0" is noise, and .truncated says it in code."""
    if not lines:
        return ""
    padding = len(str(offset + len(lines) - 1))
    out = []
    for idx, line in enumerate(lines):
        if len(line) > _MAX_LINE_LENGTH:
            line = line[:_MAX_LINE_LENGTH] + "... [line truncated]"
        out.append(f"{offset + idx:>{padding}}\u2502{line}")
    text = "\n".join(out)
    if offset - 1 + len(lines) < total:
        text += (
            f"\n\n[File truncated: showing lines {offset}-{offset + len(lines) - 1}"
            f" of {total} total. Read again with offset/limit for the rest.]"
        )
    return text


def _read(path: Path, offset: int, limit: int) -> FileResult:
    if not path.exists():
        raise FsError(f"File does not exist: {path}")
    if path.is_dir():
        raise FsError(
            f"Path is a directory: {path} — fs.glob(path={str(path)!r})"
            " lists it"
        )
    if not path.is_file():
        # A pipe, socket or device: open() on a FIFO with no writer BLOCKS
        # FOREVER, and it blocks in a worker thread that cannot be
        # cancelled — a hung cell, not a slow one.
        raise FsError(f"Not a regular file: {path} — nothing to read as text")
    if path.suffix.lower() in _IMAGE_EXTS:
        raise FsError(
            f"{path} is an image — vision.file(path={str(path)!r}) sees it,"
            " reading its bytes as text cannot"
        )
    size = path.stat().st_size
    if size > _MAX_FILE_SIZE:
        raise FsError(f"File too large: {size} bytes (max {_MAX_FILE_SIZE})")
    if _is_binary(path):
        raise FsError(f"Cannot read binary file: {path}")
    try:
        content = path.read_text(encoding="utf-8")
    except PermissionError:
        raise FsError(f"Permission denied: {path}") from None
    except OSError as e:
        raise FsError(f"Failed to read file: {e}") from None

    all_lines = content.splitlines()
    start = min(max(0, offset - 1), len(all_lines))  # clamped: past EOF is empty
    window = all_lines[start : start + limit]
    return FileResult(
        path=str(path),
        content="\n".join(window),
        text=_number(window, start + 1, len(all_lines)),
        lines=len(all_lines),
        offset=start + 1,
        shown=len(window),
    )


def _rg() -> str:
    found = shutil.which("rg")
    if found is None:
        raise FsError("ripgrep (rg) is not on PATH — fs glob and search need it")
    return found


def _excludes() -> list[str]:
    return [arg for name in _ALWAYS_EXCLUDE for arg in ("-g", f"!{name}/")]


def _json_path(field) -> str:
    """rg --json base64s a path it cannot emit as UTF-8 text. Taking only
    ``.text`` yields "" for such a file, and "" joined onto the root blames
    the ROOT DIRECTORY for a match inside it — so decode the bytes, with
    fsdecode (surrogateescape) to keep the result a real, openable path."""
    field = field or {}
    if field.get("text") is not None:
        return field["text"]
    return os.fsdecode(base64.b64decode(field.get("bytes") or ""))


def _json_line(field) -> str:
    """Same for the matched line's own bytes (a latin-1 file matches fine
    and its text arrives base64'd — without this the match renders empty)."""
    field = field or {}
    if field.get("text") is not None:
        return field["text"].rstrip("\n")
    raw = base64.b64decode(field.get("bytes") or "")
    return raw.decode("utf-8", "replace").rstrip("\n")


def _file_items(root: Path):
    """Parser for `rg --files`: one path per line, as raw bytes.

    os.fsdecode, NOT decode(errors="replace"): a replacement character makes
    a path that looks fine and does not exist, so glob would hand back
    unopenable paths and an ast walk would silently skip the file."""

    def parse(raw: bytes) -> Path | None:
        line = raw.rstrip(b"\n")
        return root / os.fsdecode(line) if line else None

    return parse


def _match_items(root: Path):
    """Parser for `rg --json`: match records become SearchMatch, everything
    else (begin/end/summary) is skipped."""

    def parse(raw: bytes) -> SearchMatch | None:
        raw = raw.rstrip(b"\n")
        if not raw:
            return None
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if record.get("type") != "match":
            return None
        data = record["data"]
        return SearchMatch(
            path=str(root / _json_path(data.get("path"))),
            line=data.get("line_number") or 0,
            text=_json_line(data.get("lines")),
        )

    return parse


def _kill_group(proc) -> None:
    """SIGKILL the child's whole process group, not just the child.

    A grandchild that inherited stdout keeps the pipe open after the child
    we killed is gone, and the drain below then waits for an EOF that will
    not arrive until it exits — ``sh -c 'echo hit; sleep 30'`` cost a full
    30s. The child is started with start_new_session=True, so its pgid is
    its pid.
    """
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()


async def _rg_stream(argv: list[str], root: Path, parse, cap: int | None):
    """Run rg with cwd=root and "." as the search path, STREAMING stdout.

    Three reasons this is not ``proc.communicate()``:

    * the cwd is not a detail — rg matches a -g pattern containing a slash
      against the path relative to the PROCESS cwd, not the search path, so
      `-g 'src/tools/*.py' /abs/root` returns nothing from anywhere else
      (slashless patterns match at any level and hide the bug). Running in
      the root makes patterns and output root-relative; callers absolutize.
    * output is unbounded — a broad pattern over a big tree is gigabytes of
      JSON. ``parse`` turns a stdout line into an item (or None to skip it)
      and the stream STOPS at ``cap`` items, killing rg's whole process
      group mid-flight and draining the pipe it was killed with, so a search
      cannot buffer the tree in the kernel. ``cap=None`` walks everything
      (the ast modes must see every file).
    * stderr goes to a temporary file, not a pipe: nothing drains it while
      stdout is being read, and a full stderr buffer would deadlock rg.

    The exit code is only read when rg finished on its own — 0 is matches, 1
    is "no matches", >=2 is an error, and a process we killed has no
    meaningful code.
    """
    err_file = tempfile.TemporaryFile()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(root),
        stdout=asyncio.subprocess.PIPE,
        stderr=err_file,
        start_new_session=True,  # its own process group — see _kill_group
    )
    items: list = []
    truncated = False
    try:
        async with asyncio.timeout(_RG_TIMEOUT):
            async for raw in proc.stdout:
                item = parse(raw)
                if item is None:
                    continue
                items.append(item)
                if cap is not None and len(items) > cap:
                    truncated = True
                    break
        if not truncated:
            await proc.wait()
            if proc.returncode not in (0, 1):
                err_file.seek(0)
                detail = err_file.read().decode(errors="replace").strip()
                raise FsError(f"ripgrep failed ({proc.returncode}): {detail}")
    except TimeoutError:
        raise FsError(f"ripgrep timed out after {_RG_TIMEOUT}s") from None
    finally:
        if proc.returncode is None:
            _kill_group(proc)
            # communicate(), NOT wait(). Breaking out of the stream early
            # leaves the StreamReader over its high-water mark, which PAUSES
            # the pipe transport: it comes off the selector, so EOF is never
            # observed and wait() blocks forever — a wedged kernel, not a
            # slow one (`yes hit` reproduces it every time; rg reproduces it
            # whenever the reader happens to be paused at the break).
            # Draining resumes the transport and reaps the child.
            await proc.communicate()
        err_file.close()
    return items, truncated


def _files_argv(file_pattern: str | None, extra: list[str] | None = None) -> list[str]:
    argv = [
        _rg(),
        "--files",
        "--no-messages",
        "--no-config",
        "--sort",
        "path",  # rg searches in parallel: unsorted output is nondeterministic
        *_excludes(),
    ]
    if file_pattern:
        argv += ["-g", file_pattern]
    return [*argv, *(extra or []), "."]


async def _glob(root: Path, pattern: str, limit: int) -> GlobResult:
    paths, truncated = await _rg_stream(
        _files_argv(None, ["-g", pattern]), root, _file_items(root), limit
    )
    return GlobResult(
        pattern=pattern,
        root=str(root),
        paths=[str(p) for p in paths[:limit]],
        truncated=truncated,
    )


async def _search(
    root: Path, pattern: str, limit: int, file_pattern: str | None
) -> SearchResult:
    argv = [
        _rg(),
        "--json",
        "--no-messages",
        "--no-config",
        "--sort",
        "path",  # deterministic hit order across files
        *_excludes(),
    ]
    if file_pattern:
        argv += ["-g", file_pattern]
    argv += ["--regexp", pattern, "."]
    matches, truncated = await _rg_stream(argv, root, _match_items(root), limit)
    return SearchResult(
        pattern=pattern,
        root=str(root),
        matches=matches[:limit],
        truncated=truncated,
    )


async def _walk(root: Path, file_pattern: str | None) -> list[Path]:
    """Every file rg will list under root — gitignore-aware, excludes
    applied, and deliberately UNCAPPED: the ast modes have to see the whole
    tree, and paths are small where matches are not."""
    files, _ = await _rg_stream(_files_argv(file_pattern), root, _file_items(root), None)
    return files


def _lang_of(path: Path) -> str | None:
    return _LANG_BY_EXT.get(path.suffix.lower())


def _candidates(files: list[Path], lang: str | None) -> list[Path]:
    """The walk, narrowed to what ast-grep can parse: one language when the
    caller named it, every mapped extension otherwise."""
    if lang:
        return [p for p in files if _lang_of(p) == lang]
    return [p for p in files if _lang_of(p)]


def _read_text(path: Path) -> str | None:
    """None for anything that is not decodable text. A tree walk turns up
    binaries, huge files and exotic encodings; in a walk those are skips,
    not errors (mode='read' raises on exactly the same conditions).

    ``newline=""`` matters: the default translates ``\\r\\n`` to ``\\n`` on
    the way in, so a one-word sub in a CRLF file came back with EVERY line
    ending flipped — and the diff hid it, because unified_diff is fed
    ``splitlines()``, which strips ``\\r`` from both sides. A replace edits
    the bytes it matched and leaves the rest of the file exactly alone.
    """
    try:
        if path.stat().st_size > _MAX_FILE_SIZE or _is_binary(path):
            return None
        with path.open("r", encoding="utf-8", newline="") as fh:
            return fh.read()
    except (OSError, UnicodeDecodeError):
        return None


def _parse(text: str, lang: str, pattern: str):
    """(root, matches). A bad PATTERN raises RuntimeError in the binding,
    which becomes an FsError naming the pattern."""
    from ast_grep_py import SgRoot

    try:
        root = SgRoot(text, lang).root()
        return root, root.find_all(pattern=pattern)
    except RuntimeError as e:
        raise FsError(f"ast-grep cannot match pattern {pattern!r}: {e}") from None


def _match_text(node) -> str:
    text = " ".join(node.text().split())
    return text if len(text) <= _MATCH_TEXT_MAX else text[:_MATCH_TEXT_MAX] + "\u2026"


def _expand(rewrite: str, node) -> str:
    """Substitute the pattern's own metavariables into the rewrite string —
    the binding's ``replace()`` inserts literally, there is no fix engine.

    Only metavars the pattern actually CAPTURED expand, so a ``$`` that
    belongs to the target language (a JS template literal, a shell variable,
    a PHP variable) survives untouched. That is ast-grep's own rule, and it
    is why ``$NAME`` needs no escaping here.

    A ``$$$MULTI`` expands to the SOURCE SPAN it captured, not to its
    captures joined: tree-sitter hands back the punctuation too (``$$$REST``
    on ``join(a, b, c)`` is [b, ",", c]), so joining re-invents separators
    and produces ``b, ,, c``. First capture's start to last capture's end,
    sliced out of the root text, is the original source verbatim.
    """

    def sub(match: re.Match) -> str:
        token = match.group(0)
        name = token.lstrip("$")
        if token.startswith("$$$"):
            multi = node.get_multiple_matches(name)
            if not multi:
                return token
            source = node.get_root().root().text()
            return source[
                multi[0].range().start.index : multi[-1].range().end.index
            ]
        hit = node.get_match(name)
        return hit.text() if hit is not None else token

    return _METAVAR.sub(sub, rewrite)


def _ast_scan(files: list[Path], pattern: str, lang: str | None, limit: int):
    """Structural search, synchronous — tree-sitter parsing is CPU work and
    belongs off the kernel's loop. Stops at limit matches."""
    matches: list[SearchMatch] = []
    for path in files:
        text = _read_text(path)
        if text is None:
            continue
        _, nodes = _parse(text, lang or _lang_of(path), pattern)
        for node in nodes:
            matches.append(
                SearchMatch(str(path), node.range().start.line + 1, _match_text(node))
            )
            if len(matches) > limit:
                return matches[:limit], True
    return matches, False


def _non_overlapping(nodes: list) -> list:
    """The matches to actually edit: outermost wins, left to right.

    A greedy pattern (``$CALL``, ``$$$BODY``) matches NESTED nodes too, and
    commit_edits on overlapping ranges does not complain — it splices
    garbage out of the file (``f(g(x))`` came back as ``wrapped(f(g(x))\\n)``
    from the pattern ``$CALL``). So overlapping matches are dropped, the
    same non-overlapping scan re.sub does, and the caller reports how many.
    """
    ordered = sorted(
        nodes, key=lambda n: (n.range().start.index, -n.range().end.index)
    )
    kept = []
    end = -1
    for node in ordered:
        span = node.range()
        if span.start.index >= end:
            kept.append(node)
            end = span.end.index
    return kept


def _plan_rewrites(files: list[Path], pattern: str, rewrite: str, lang: str | None):
    """Every (path, old_text, new_text) the rewrite would produce, computed
    BEFORE anything is written: a bad pattern — or one unwritable file —
    fails with the whole tree untouched."""
    planned: list[tuple[Path, str, str]] = []
    scanned = 0
    matches = 0
    skipped = 0
    for path in files:
        text = _read_text(path)
        if text is None:
            continue
        scanned += 1
        root, nodes = _parse(text, lang or _lang_of(path), pattern)
        if not nodes:
            continue
        kept = _non_overlapping(nodes)
        skipped += len(nodes) - len(kept)
        matches += len(kept)
        new_text = root.commit_edits(
            [node.replace(_expand(rewrite, node)) for node in kept]
        )
        if new_text == text:
            continue
        if not os.access(path, os.W_OK):
            raise FsError(f"permission denied: {path} — nothing was written")
        planned.append((path, text, new_text))
    return planned, scanned, matches, skipped


async def _ast(
    root: Path, pattern: str, lang: str | None, file_pattern: str | None, limit: int
) -> SearchResult:
    files = _candidates(await _walk(root, file_pattern), lang)
    matches, truncated = await asyncio.to_thread(_ast_scan, files, pattern, lang, limit)
    return SearchResult(
        pattern=pattern, root=str(root), matches=matches, truncated=truncated
    )


def _planned_edit(path: Path, old_text: str, new_text: str) -> EditResult:
    """The EditResult a dry run returns: the same shape write() produces,
    down to the unified diff, without touching the file."""
    diff = "\n".join(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=f"a/{path.name}",
            tofile=f"b/{path.name}",
            lineterm="",
        )
    )
    return EditResult(path=str(path), old_text=old_text, new_text=new_text, diff=diff)


async def _finish(planned: list, dry_run: bool, **fields) -> RewriteResult:
    """Write the plan — or don't — and build the result.

    Shared by rewrite and sub so both are all-or-nothing, both diff
    identically, and a dry run is the same code path with the write skipped.
    """
    if dry_run:
        results = [_planned_edit(p, old, new) for p, old, new in planned]
    else:
        # Call-time import on purpose: reload() refreshes fs BEFORE write, so
        # a module-level `from .write_tool import write` keeps the stale function.
        from .write_tool import write

        results = [await write(str(path), new) for path, _, new in planned]
    return RewriteResult(files=results, dry_run=dry_run, **fields)


async def _rewrite(
    root: Path,
    pattern: str,
    rewrite: str,
    lang: str | None,
    file_pattern: str | None,
    dry_run: bool,
) -> RewriteResult:
    files = _candidates(await _walk(root, file_pattern), lang)
    planned, scanned, matches, skipped = await asyncio.to_thread(
        _plan_rewrites, files, pattern, rewrite, lang
    )
    return await _finish(
        planned,
        dry_run,
        pattern=pattern,
        rewrite=rewrite,
        root=str(root),
        scanned=scanned,
        matches=matches,
        skipped=skipped,
    )


def _plan_subs(files: list[Path], pattern: str, replacement: str):
    """(planned, scanned, matches) for a regex replace — the quadrant ast
    cannot reach: toml, sql, ini, csv, vue, svelte, and every other file
    whose language ast-grep has no grammar for.

    The replacement is a Python replacement template (``\\1``,
    ``\\g<name>``), because inventing a second metavar syntax next to
    ast-grep's would be one more thing to remember and one more way to be
    wrong. Same all-or-nothing rule as the ast path: every file is planned,
    and one unwritable file fails the whole operation before any write.
    """
    try:
        rx = re.compile(pattern)
    except re.error as e:
        raise FsError(f"cannot compile pattern {pattern!r}: {e}") from None
    try:
        # re parses the template even when nothing matches, so one probe on
        # an empty string validates it before a single file is read: a bad
        # backreference is the caller's mistake, not an IndexError from deep
        # inside a loop over their tree.
        rx.subn(replacement, "")
    except (re.error, IndexError) as e:
        raise FsError(f"cannot apply replacement {replacement!r}: {e}") from None
    planned: list[tuple[Path, str, str]] = []
    scanned = 0
    matches = 0
    for path in files:
        text = _read_text(path)
        if text is None:
            continue
        scanned += 1
        new_text, count = rx.subn(replacement, text)
        if not count:
            continue
        matches += count
        if new_text == text:
            # A replacement that reproduces its source is a match, not a
            # change — the same reading the ast path gives, so changed == 0
            # with matches > 0 means "it hit, it was a no-op".
            continue
        if not os.access(path, os.W_OK):
            raise FsError(f"permission denied: {path} — nothing was written")
        planned.append((path, text, new_text))
    return planned, scanned, matches


async def _sub(
    root: Path,
    pattern: str,
    replacement: str,
    file_pattern: str | None,
    dry_run: bool,
) -> RewriteResult:
    # Deliberately NOT _candidates(): the point of sub is the files ast-grep
    # cannot parse, so the walk is narrowed only by file_pattern.
    files = await _walk(root, file_pattern)
    planned, scanned, matches = await asyncio.to_thread(
        _plan_subs, files, pattern, replacement
    )
    return await _finish(
        planned,
        dry_run,
        pattern=pattern,
        rewrite=replacement,
        root=str(root),
        scanned=scanned,
        matches=matches,
        syntax="regex",
    )


def _walk_root(path: str | None, pattern: str | None, mode: str) -> Path:
    if not pattern:
        raise FsError(f"fs.{mode} requires pattern=")
    try:
        root = _resolve_path(path or ".")
    except ValueError as e:
        raise FsError(str(e)) from None
    if not root.is_dir():
        raise FsError(f"not a directory: {root}")
    return root


def _check_lang(lang: str | None) -> None:
    if lang is not None and lang not in _LANGS:
        raise FsError(
            f"unsupported ast language {lang!r} — expected one of:"
            f" {', '.join(_LANGS)}"
        )


class Fs:
    """Read a file, glob for files, search their contents, or replace across a
    tree — by syntax (ast/rewrite) or by regex (search/sub).

    Two replacement syntaxes, so two ways to be wrong: ``rewrite`` uses
    ast-grep metavariables ($A, $$$ARGS); ``sub`` uses a Python regex template
    (\\1, \\g<name>). ``rewrite=""`` deletes every match. Both plan the WHOLE
    tree before writing any of it, so a wide pattern is worth ``dry_run=True``
    first.

    The model sees only what the cell PRINTS — print(r.text) after a
    read/search/ast, print(r.summary) or print(r.diff) after a rewrite/sub.
    The client gets its own view regardless: a read as a read-kind call, a
    rewrite/sub as one edit-kind diff call PER FILE plus a summary call.
    """

    @staticmethod
    @subtool(tool="fs", mode="read")
    async def read(
        path: str | None = None, offset: int = 1, limit: int | None = None
    ) -> FileResult:
        """Read a file as text. Returns FileResult (.content raw, .text
        line-numbered, .lines, .offset, .shown, .truncated).

        Args:
            path: the file. Required. Absolute, or relative to cwd.
            offset: 1-indexed first line (default 1).
            limit: lines to show (default 2000).

        Raises:
            FsError: missing path, or a directory/image/binary/oversized file.
        """
        if not path:
            raise FsError("fs.read requires path=")
        try:
            target = _resolve_path(path)
        except ValueError as e:
            raise FsError(str(e)) from None
        return await asyncio.to_thread(_read, target, int(offset), _cap(limit, "read"))

    @staticmethod
    @subtool(tool="fs", mode="glob")
    async def glob(
        path: str | None = None,
        pattern: str | None = None,
        limit: int | None = None,
        file_pattern: str | None = None,
    ) -> GlobResult:
        """Glob for files. Returns GlobResult (.paths, .truncated).

        Args:
            path: root directory to walk (default: cwd).
            pattern: a gitignore-style glob ("**/*.py"). Required.
            limit: files to keep (default 500).
            file_pattern: restrict the walk to files matching a glob.

        Raises:
            FsError: missing pattern, or path is not a directory.
        """
        root = _walk_root(path, pattern, "glob")
        return await _glob(root, pattern, _cap(limit, "glob"))

    @staticmethod
    @subtool(tool="fs", mode="search")
    async def search(
        path: str | None = None,
        pattern: str | None = None,
        limit: int | None = None,
        file_pattern: str | None = None,
    ) -> SearchResult:
        """Search file contents by regex (ripgrep). Returns SearchResult
        (.matches of SearchMatch(path, line, text), .paths, .text, .truncated).

        Args:
            path: root directory to walk (default: cwd).
            pattern: an rg regex ("(?i)" for case-insensitive). Required.
            limit: matches to keep (default 200).
            file_pattern: restrict the walk to files matching a glob (rg -g).

        Raises:
            FsError: missing pattern, a regex that will not compile, ripgrep
                absent, or path is not a directory.
        """
        root = _walk_root(path, pattern, "search")
        return await _search(root, pattern, _cap(limit, "search"), file_pattern)

    @staticmethod
    @subtool(tool="fs", mode="ast")
    async def ast(
        path: str | None = None,
        pattern: str | None = None,
        lang: str | None = None,
        file_pattern: str | None = None,
        limit: int | None = None,
    ) -> SearchResult:
        """Search by syntax-tree shape (ast-grep). Returns SearchResult.

        Args:
            path: root directory to walk (default: cwd).
            pattern: an ast-grep pattern ($NAME one node, $$$NAME many).
                Required.
            lang: one grammar instead of every mapped extension.
            file_pattern: restrict the walk to files matching a glob.
            limit: matches to keep (default 200).

        Raises:
            FsError: missing pattern, unsupported language, an unmatchable
                pattern, or path is not a directory.
        """
        root = _walk_root(path, pattern, "ast")
        _check_lang(lang)
        return await _ast(root, pattern, lang, file_pattern, _cap(limit, "search"))

    @staticmethod
    @subtool(tool="fs", mode="rewrite")
    async def rewrite(
        path: str | None = None,
        pattern: str | None = None,
        rewrite: str | None = None,
        lang: str | None = None,
        file_pattern: str | None = None,
        dry_run: bool = False,
    ) -> RewriteResult:
        """Replace across a tree by syntax (ast-grep). Returns RewriteResult
        (.files of EditResult, .paths, .changed, .scanned, .matches, .diff,
        .syntax, .dry_run, .summary).

        Args:
            path: root directory to walk (default: cwd).
            pattern: an ast-grep pattern. Required.
            rewrite: the replacement, ast-grep metavariables substituted
                ($A, $$$ARGS); "" deletes every match. Required.
            lang: one grammar instead of every mapped extension.
            file_pattern: restrict the walk to files matching a glob.
            dry_run: plan every file and report what WOULD change, writing
                nothing.

        Raises:
            FsError: missing pattern/rewrite, unsupported language, an
                unmatchable pattern, or an unwritable file mid-plan.
        """
        root = _walk_root(path, pattern, "rewrite")
        if rewrite is None:
            raise FsError("fs.rewrite requires rewrite=")
        _check_lang(lang)
        return await _rewrite(root, pattern, rewrite, lang, file_pattern, dry_run)

    @staticmethod
    @subtool(tool="fs", mode="sub")
    async def sub(
        path: str | None = None,
        pattern: str | None = None,
        rewrite: str | None = None,
        file_pattern: str | None = None,
        dry_run: bool = False,
    ) -> RewriteResult:
        """Replace across a tree by regex (Python re). Returns RewriteResult.

        Args:
            path: root directory to walk (default: cwd).
            pattern: a Python regex (named groups allowed). Required.
            rewrite: a Python replacement template (\\1, \\g<name>), NOT
                ast-grep metavars; "" deletes every match. Required.
            file_pattern: restrict the walk to files matching a glob.
            dry_run: plan every file and report what WOULD change, writing
                nothing.

        Raises:
            FsError: missing pattern/rewrite, a regex that will not compile, a
                replacement template that will not apply, or an unwritable
                file mid-plan.
        """
        root = _walk_root(path, pattern, "sub")
        if rewrite is None:
            raise FsError("fs.sub requires rewrite=")
        return await _sub(root, pattern, rewrite, file_pattern, dry_run)


fs = Fs
