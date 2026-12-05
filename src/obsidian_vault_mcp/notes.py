"""Frontmatter construction, filename derivation, path containment, atomic writes."""

from __future__ import annotations

import os
import re
import stat as stat_module
import tempfile
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)

_SLUG_STRIP = re.compile(r"[^\w\s-]", re.UNICODE)
_SLUG_SPACE = re.compile(r"[\s_-]+")

# The vault's Obsidian Linter writes `updated` (and `created`) as
# `YYYY-MM-DD HH:mm:ss[Z]` in UTC. Match it exactly, or every note the server
# touches carries a second timestamp style and the Linter rewrites it on the
# next human edit.
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%SZ"

_TIMESTAMP_TAG = "tag:yaml.org,2002:timestamp"


class NoteError(ValueError):
    """Raised for any caller-supplied input we refuse."""


class Timestamp(str):
    """A YAML timestamp kept as the exact text it was written as.

    PyYAML's safe loader turns `2026-09-01 12:00:00Z` into a datetime, and the
    dumper writes that back as `2026-09-01 12:00:00+00:00`: a rewrite of every
    timestamp in every note the server updates. Keeping the text verbatim, and
    emitting it unquoted, leaves timestamps byte-for-byte as they were.
    """


def utcnow() -> Timestamp:
    return Timestamp(datetime.now(UTC).strftime(TIMESTAMP_FORMAT))


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_constructor(
    _TIMESTAMP_TAG, lambda loader, node: Timestamp(loader.construct_scalar(node))
)


class _Dumper(yaml.SafeDumper):
    """Write frontmatter the way Obsidian's Properties editor does.

    Block lists are indented under their key (`tags:\\n  - x`, not `tags:\\n- x`),
    empty values stay empty (`aliases:`, not `aliases: null`), timestamps are
    unquoted, and a value that needs quoting gets double quotes, as the Linter's
    escape-yaml-special-characters rule writes it.
    """

    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        return super().increase_indent(flow, False)

    def choose_scalar_style(self) -> str | None:
        style = super().choose_scalar_style()
        return '"' if style == "'" else style


def _represent_str(dumper: _Dumper, data: str) -> yaml.ScalarNode:
    # A string that YAML would read back as a timestamp is written unquoted
    # with the timestamp tag, as Obsidian writes dates; any other string keeps
    # PyYAML's quoting rules, which is what makes injection via a title inert.
    if dumper.resolve(yaml.ScalarNode, data, (True, False)) == _TIMESTAMP_TAG:
        return dumper.represent_scalar(_TIMESTAMP_TAG, data)
    return dumper.represent_str(data)


_Dumper.add_representer(str, _represent_str)
_Dumper.add_representer(Timestamp, _represent_str)
_Dumper.add_representer(
    type(None), lambda dumper, _: dumper.represent_scalar("tag:yaml.org,2002:null", "")
)


def dump_frontmatter(frontmatter: dict[str, Any]) -> str:
    return yaml.dump(
        frontmatter,
        Dumper=_Dumper,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=2**31 - 1,  # never fold a long title or description across lines
    )


def normalize_newlines(text: str) -> str:
    """The vault is LF everywhere (`* text=auto eol=lf`); so is everything we write."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


# ---- tables -----------------------------------------------------------------
#
# Obsidian's Live Preview table editor rewrites a whole table, padded, the
# moment a cell is touched. Writing tables already padded the same way means a
# human opening or clicking into a note the server wrote causes no git change.

_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_TABLE_SEP_RE = re.compile(r"^\|(\s*:?-+:?\s*\|)+\s*$")
_TABLE_MIN_WIDTH = 3


def _js_len(text: str) -> int:
    """String length as Obsidian (JavaScript) counts it: UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def _split_row(line: str) -> list[str]:
    s = line.strip()[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells, cur, i = [], "", 0
    while i < len(s):
        if s[i] == "\\" and i + 1 < len(s):
            cur += s[i : i + 2]
            i += 2
            continue
        if s[i] == "|":
            cells.append(cur.strip())
            cur = ""
        else:
            cur += s[i]
        i += 1
    cells.append(cur.strip())
    return cells


def _format_table(lines: list[str]) -> list[str]:
    rows = [_split_row(line) for line in lines]
    ncol = len(rows[0])
    if any(len(r) != ncol for r in rows):
        return lines  # ragged: leave it exactly as written rather than guess
    header, sep, body = rows[0], rows[1], rows[2:]
    widths = [
        max([_TABLE_MIN_WIDTH] + [_js_len(r[c]) for r in [header, *body]]) for c in range(ncol)
    ]

    def sep_cell(spec: str, width: int) -> str:
        left, right = spec.startswith(":"), spec.endswith(":")
        return (":" if left else "") + "-" * (width - left - right) + (":" if right else "")

    out = []
    for idx, row in enumerate([header, sep, *body]):
        if idx == 1:
            cells = [sep_cell(row[c], widths[c]) for c in range(ncol)]
        else:
            cells = [row[c] + " " * (widths[c] - _js_len(row[c])) for c in range(ncol)]
        out.append("| " + " | ".join(cells) + " |")
    return out


def format_tables(text: str) -> str:
    """Pad every markdown table outside code fences to Obsidian's layout."""
    lines = text.split("\n")
    out: list[str] = []
    in_fence = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if _FENCE_RE.match(line):
            in_fence = not in_fence
        if (
            not in_fence
            and line.startswith("|")
            and i + 1 < len(lines)
            and _TABLE_SEP_RE.match(lines[i + 1])
        ):
            j = i + 2
            while j < len(lines) and lines[j].startswith("|"):
                j += 1
            out.extend(_format_table(lines[i:j]))
            i = j
            continue
        out.append(line)
        i += 1
    return "\n".join(out)


def prepare_body(body: str) -> str:
    return format_tables(normalize_newlines(body))


def slugify(title: str, max_len: int = 60) -> str:
    norm = unicodedata.normalize("NFKD", title)
    norm = _SLUG_STRIP.sub("", norm).strip()
    slug = _SLUG_SPACE.sub("-", norm).strip("-").lower()
    slug = slug[:max_len].rstrip("-")
    return slug or "note"


# Never writable, wherever they appear in the path. Corrupting these breaks the
# vault, the repo, or the index in ways a note edit should never be able to.
DENIED_COMPONENTS = frozenset({".git", ".obsidian", ".ai-tmp", ".trash"})


def resolve_writable(vault: Path, allowed: Sequence[str], relative: str) -> Path:
    """Resolve a vault-relative path, refusing anything outside the writable scope.

    `allowed` is a list of vault-relative folders; an entry of "." means the
    whole vault. DENIED_COMPONENTS are refused regardless of scope.
    """
    if "\x00" in relative:
        raise NoteError("path contains a NUL byte")
    candidate = Path(relative)
    if candidate.is_absolute():
        raise NoteError("path must be vault-relative")

    vault = vault.resolve()
    target = (vault / candidate).resolve()
    if target == vault or vault not in target.parents:
        raise NoteError(f"path escapes the vault: {relative!r}")

    parts = target.relative_to(vault).parts
    if DENIED_COMPONENTS.intersection(parts):
        raise NoteError(f"path is in a protected directory: {relative!r}")

    if any(root in (".", "", "/") for root in allowed):
        return target
    for root in allowed:
        scope = (vault / root).resolve()
        if target == scope or scope in target.parents:
            return target
    raise NoteError(
        f"{relative!r} is outside the writable scope ({', '.join(allowed)}). "
        "Set WRITABLE_PATHS to widen it."
    )


def diagnose_path(vault: Path, target: Path) -> str | None:
    """Explain precisely why `target` is not a readable, writable note.

    `Path.is_file()` returns False for "does not exist" and for "a parent
    directory is not traversable by this uid" alike, so a permissions problem
    reads as a missing file and sends you hunting for a path that is right
    there. Walk the chain and name the component that actually failed.
    """
    vault = vault.resolve()
    parts = target.relative_to(vault).parts
    current = vault
    for i, part in enumerate(parts):
        current = current / part
        last = i == len(parts) - 1
        try:
            st = os.stat(current)
        except FileNotFoundError:
            return None if last else f"directory does not exist: {_rel(vault, current)}"
        except PermissionError:
            return (
                f"permission denied on {_rel(vault, current)} — the uid this "
                "container runs as cannot traverse it. Check ownership of the "
                "vault against the `user:` setting."
            )
        if last:
            if not stat_module.S_ISREG(st.st_mode):
                return f"{_rel(vault, current)} is not a regular file"
            if not os.access(current, os.R_OK):
                return f"permission denied reading {_rel(vault, current)}"
            if not os.access(current.parent, os.W_OK | os.X_OK):
                return (
                    f"permission denied writing in {_rel(vault, current.parent)} — "
                    "the note exists but cannot be replaced by this uid."
                )
        elif not os.access(current, os.X_OK):
            return (
                f"permission denied entering {_rel(vault, current)} — the uid this "
                "container runs as cannot traverse it."
            )
    return None


def _rel(vault: Path, path: Path) -> str:
    return path.relative_to(vault).as_posix()


def suggest_paths(vault: Path, allowed: Sequence[str], wanted: str, limit: int = 5) -> list[str]:
    """Nearest existing notes to a path that missed, for the error message.

    A bare "no such note" leaves an agent with nowhere to go but retrying the
    same wrong path, which is exactly what it does.
    """
    import difflib

    roots = [vault] if any(r in (".", "", "/") for r in allowed) else [
        (vault / r) for r in allowed
    ]
    candidates: list[str] = []
    for root in roots:
        if not root.is_dir():
            continue
        for path in root.rglob("*.md"):
            if DENIED_COMPONENTS.intersection(path.parts):
                continue
            candidates.append(path.relative_to(vault).as_posix())
            if len(candidates) > 5000:  # don't walk an enormous vault forever
                break
    # A path that looks identical but differs in Unicode is the nastiest miss:
    # NBSP vs space, NFD vs NFC from a macOS-written filename, a curly
    # apostrophe. It is invisible in terminal output and in the error message,
    # so match on a folded form and then say exactly what differs.
    folded_wanted = _fold(wanted)
    for candidate in candidates:
        if candidate != wanted and _fold(candidate) == folded_wanted:
            return [f"{candidate} (differs only in unicode: {_escape(candidate)})"]

    wanted_name = Path(wanted).name.lower()
    by_name = [c for c in candidates if Path(c).name.lower() == wanted_name]
    if by_name:
        return by_name[:limit]
    return difflib.get_close_matches(wanted, candidates, n=limit, cutoff=0.5)


def _fold(text: str) -> str:
    """Normalize away the differences that make two paths look identical."""
    normalized = unicodedata.normalize("NFC", text)
    return "".join(" " if ch.isspace() else ch for ch in normalized).casefold()


def _escape(text: str) -> str:
    """Show non-ASCII characters as escapes so the difference is visible."""
    return "".join(ch if ch.isascii() and ch.isprintable() else f"\\u{ord(ch):04x}" for ch in text)


def resolve_within(root: Path, relative: str) -> Path:
    """Resolve `relative` under `root`, refusing anything that escapes it.

    Guards against absolute paths, `..` traversal, NUL bytes, and
    symlinked parents that point outside the vault.
    """
    if "\x00" in relative:
        raise NoteError("path contains a NUL byte")
    candidate = Path(relative)
    if candidate.is_absolute():
        raise NoteError("path must be vault-relative")
    root = root.resolve()
    target = (root / candidate).resolve()
    if target == root or root not in target.parents:
        raise NoteError(f"path escapes {root}: {relative!r}")
    return target


def _validate_extra(extra: dict[str, Any] | None, reserved: frozenset[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (extra or {}).items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z][\w-]*", key):
            raise NoteError(f"invalid frontmatter key: {key!r}")
        if key in reserved:
            raise NoteError(f"frontmatter key {key!r} is managed by the server")
        if not _is_scalar_or_list(value):
            raise NoteError(f"frontmatter value for {key!r} must be a scalar or list of scalars")
        out[key] = value
    return out


def _is_scalar_or_list(value: Any) -> bool:
    if value is None or isinstance(value, str | int | float | bool):
        return True
    return isinstance(value, list) and all(
        v is None or isinstance(v, str | int | float | bool) for v in value
    )


def build_note(
    *,
    note_id: str,
    title: str,
    body: str,
    created: str,
    tags: list[str] | None = None,
    source: str | None = None,
    status: str = "active",
    extra: dict[str, Any] | None = None,
    reserved: frozenset[str] = frozenset(),
) -> str:
    title = title.strip()
    if not title:
        raise NoteError("title must not be empty")
    if not body.strip():
        raise NoteError("body must not be empty")

    fm: dict[str, Any] = {"id": note_id, "title": title, "created": created, "status": status}
    if source:
        fm["source"] = source
    if tags:
        bad = [t for t in tags if not isinstance(t, str) or not t.strip()]
        if bad:
            raise NoteError("tags must be non-empty strings")
        fm["tags"] = [t.strip().lstrip("#") for t in tags]
    fm.update(_validate_extra(extra, reserved))

    return f"---\n{dump_frontmatter(fm)}---\n\n{prepare_body(body).strip()}\n"


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    match = FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    loaded = yaml.load(match.group(1), Loader=_Loader) or {}  # a SafeLoader subclass
    if not isinstance(loaded, dict):
        raise NoteError("frontmatter is not a mapping")
    return loaded, text[match.end():]


def render(frontmatter: dict[str, Any], body: str) -> str:
    """Reassemble a note. `body` is used as given, leading blank lines included,
    so a body from `split_frontmatter` comes back exactly as it was."""
    body = prepare_body(body)
    if not frontmatter:
        return body
    return f"---\n{dump_frontmatter(frontmatter)}---\n{body}"


def unique_path(directory: Path, slug: str, note_id: str) -> Path:
    """`slug.md`, falling back to `slug-<id8>.md` when taken.

    Keeps wikilink-friendly filenames in the common case without letting a
    second note with the same title clobber the first.
    """
    candidate = directory / f"{slug}.md"
    if not candidate.exists():
        return candidate
    return directory / f"{slug}-{note_id[-8:].lower()}.md"


def atomic_write(dest: Path, content: str, tmp_root: Path) -> None:
    """Write via a temp file on the same filesystem, then rename into place.

    The rename is what makes this safe: OHS's chokidar watcher and any git
    operation see either the old file or the complete new one, never a
    half-written note.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_root.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=tmp_root, suffix=".md")
    tmp_path = Path(tmp_name)
    try:
        # newline="\n": write LF even where the platform default is CRLF.
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(normalize_newlines(content))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    dir_fd = os.open(dest.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
