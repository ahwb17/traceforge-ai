"""Text chunking for DevFlow AI training data.

A self-contained, dependency-free chunker that splits plain text and markdown
into retrieval- and fine-tuning-friendly chunks. It prefers paragraph and
sentence boundaries, falls back to hard character cuts only when a single span
exceeds the budget, and carries configurable boundary-aligned overlap between
consecutive chunks.

The public API is two functions:

* :func:`chunk_text` — plain text, split at paragraph then sentence boundaries.
* :func:`chunk_markdown` — additionally keeps heading context (``section``) and
  keeps code fences intact, splitting oversized fences body-line by body-line.

Both return :class:`Chunk` objects with a stable ``chunk_id``, 1-based
``start_line`` / ``end_line``, and (for markdown) the heading ``section`` path.
"""

from __future__ import annotations

import ast
import bisect
import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE_MARKERS = ("```", "~~~")
_SENTENCE_END_CHARS = set("。！？!?；;")
_MAX_CHUNKS = 50_000
_MARKDOWN_SUFFIXES = {".md", ".markdown", ".mdx", ".pdf", ".docx"}


@dataclass(frozen=True)
class Chunk:
    """One chunk produced by :func:`chunk_text` or :func:`chunk_markdown`."""

    text: str
    index: int
    start_line: int | None
    end_line: int | None
    chunk_id: str
    section: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class _Unit:
    """An internal span of source text plus its line/section provenance.

    ``text`` is the content that will be placed in a chunk; ``start`` / ``end``
    are character offsets into the original source used only to recover line
    numbers. For the wrapped pieces produced by fence splitting, ``text`` is a
    reconstructed fence fragment while ``start`` / ``end`` still delimit the
    body lines it was cut from.
    """

    text: str
    start: int
    end: int
    section: tuple[str, ...] = ()


class _LineIndex:
    """Maps a character offset to a 1-based line number via bisection."""

    def __init__(self, text: str) -> None:
        self._starts = [0]
        for position, char in enumerate(text):
            if char == "\n":
                self._starts.append(position + 1)

    def line(self, offset: int) -> int:
        return bisect.bisect_right(self._starts, offset)


def _validate(chunk_size: int, overlap: int) -> None:
    if chunk_size <= 0:
        raise ValueError("chunk_size must be greater than zero")
    if overlap < 0 or overlap >= chunk_size:
        raise ValueError("overlap must satisfy 0 <= overlap < chunk_size")


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _chunk_id(index: int, text: str) -> str:
    return hashlib.sha256(f"{index}\x1f{text}".encode("utf-8")).hexdigest()[:24]


def _sentence_spans(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """Return contiguous ``[s, e)`` spans covering ``[start, end)``.

    Spans end after Chinese terminators (``。！？；;``), after English
    terminators (``.!?``) that are followed by whitespace, and at single
    newlines. The separators themselves are excluded, so consecutive spans are
    separated by whitespace only.
    """

    spans: list[tuple[int, int]] = []
    cursor = start
    index = start
    while index < end:
        char = text[index]
        if char in _SENTENCE_END_CHARS:
            boundary = index + 1
            while boundary < end and text[boundary] in " \t":
                boundary += 1
            spans.append((cursor, boundary))
            cursor = boundary
            index = boundary
        elif char in ".!?" and index + 1 < end and text[index + 1] in " \t\n":
            boundary = index + 1
            while boundary < end and text[boundary] in " \t":
                boundary += 1
            spans.append((cursor, boundary))
            cursor = boundary
            index = boundary
        elif char == "\n":
            spans.append((cursor, index))
            cursor = index + 1
            index += 1
        else:
            index += 1
    if cursor < end:
        spans.append((cursor, end))
    return [span for span in spans if span[0] < span[1]]


def _plain_units(text: str) -> list[_Unit]:
    """Split plain text into paragraph-level units."""

    units: list[_Unit] = []
    cursor = 0
    for match in re.finditer(r"\n[ \t]*\n+", text):
        _append_paragraph_unit(units, text, cursor, match.start())
        cursor = match.end()
    _append_paragraph_unit(units, text, cursor, len(text))
    return units


def _append_paragraph_unit(
    units: list[_Unit], text: str, start: int, end: int, section: tuple[str, ...] = ()
) -> None:
    while start < end and text[start] in " \t\n":
        start += 1
    if start >= end:
        return
    content = text[start:end].rstrip("\n").rstrip(" \t")
    if not content.strip():
        return
    units.append(_Unit(content, start, start + len(content), section))


def _markdown_units(text: str) -> list[_Unit]:
    """Split markdown into paragraph units, tracking heading ``section`` paths
    and keeping code fences as atomic units."""

    units: list[_Unit] = []
    raw_lines = text.splitlines(keepends=True)
    headings: list[tuple[int, str]] = []
    fence: str | None = None
    fence_start: int | None = None
    para_start: int | None = None

    def section() -> tuple[str, ...]:
        return tuple(title for _, title in headings)

    def close_paragraph(end_offset: int) -> None:
        nonlocal para_start
        if para_start is None:
            return
        content = text[para_start:end_offset].rstrip("\n").rstrip(" \t")
        if content.strip():
            units.append(_Unit(content, para_start, para_start + len(content), section()))
        para_start = None

    offset = 0
    for line in raw_lines:
        stripped = line.strip()
        line_start = offset
        offset += len(line)

        if fence is not None:
            if stripped.startswith(fence):
                units.append(_Unit(text[fence_start:offset], fence_start, offset, section()))
                fence = None
                fence_start = None
            continue

        if stripped.startswith(_FENCE_MARKERS):
            close_paragraph(line_start)
            fence = stripped[:3]
            fence_start = line_start
            continue

        heading = _HEADING_RE.match(stripped)
        if heading:
            close_paragraph(line_start)
            level = len(heading.group(1))
            title = heading.group(2).strip()
            while headings and headings[-1][0] >= level:
                headings.pop()
            headings.append((level, title))
            continue

        if not stripped:
            close_paragraph(line_start)
            continue

        if para_start is None:
            para_start = line_start
    close_paragraph(offset)
    return units


def _size_units(units: list[_Unit], chunk_size: int, source: str) -> list[_Unit]:
    """Split any unit still larger than ``chunk_size`` into smaller units."""

    sized: list[_Unit] = []
    for unit in units:
        if len(unit.text) <= chunk_size:
            sized.append(unit)
        elif unit.text.startswith(_FENCE_MARKERS):
            sized.extend(_split_fence(unit, chunk_size, source))
        else:
            sized.extend(_split_paragraph(unit, chunk_size, source))
    return sized


def _split_paragraph(unit: _Unit, chunk_size: int, source: str) -> list[_Unit]:
    spans = _sentence_spans(source, unit.start, unit.end)
    result: list[_Unit] = []
    for s, e in spans:
        while s < e and source[s] in " \t":
            s += 1
        if s >= e:
            continue
        if e - s <= chunk_size:
            result.append(_Unit(source[s:e], s, e, unit.section))
            continue
        for i in range(s, e, chunk_size):
            stop = min(e, i + chunk_size)
            result.append(_Unit(source[i:stop], i, stop, unit.section))
    return result or [unit]


def _split_fence(unit: _Unit, chunk_size: int, source: str) -> list[_Unit]:
    text = source[unit.start:unit.end]
    raw_lines = text.splitlines(keepends=True)
    if len(raw_lines) < 2:
        return [unit]
    marker = raw_lines[0].lstrip()[:3]
    has_closer = len(raw_lines) > 1 and raw_lines[-1].lstrip().startswith(marker)
    body = raw_lines[1:-1] if has_closer else raw_lines[1:]
    if not body:
        return [unit]

    opener = raw_lines[0]
    body_limit = max(1, chunk_size - len(opener) - len(marker) - 2)

    line_offsets: list[int] = []
    acc = 0
    for line in raw_lines:
        line_offsets.append(acc)
        acc += len(line)

    result: list[_Unit] = []
    buf: list[str] = []
    buf_size = 0
    buf_start = unit.start + len(opener)
    for index, line in enumerate(body):
        if buf and buf_size + len(line) > body_limit:
            result.append(_make_fence_unit(opener, marker, buf, buf_start, buf_start + buf_size, unit.section))
            buf = []
            buf_size = 0
            buf_start = unit.start + len(opener) + line_offsets[index + 1]
        if not buf:
            buf_start = unit.start + len(opener) + line_offsets[index + 1]
        buf.append(line)
        buf_size += len(line)
    if buf:
        result.append(_make_fence_unit(opener, marker, buf, buf_start, buf_start + buf_size, unit.section))
    return result


def _make_fence_unit(
    opener: str,
    marker: str,
    buf: list[str],
    start: int,
    end: int,
    section: tuple[str, ...],
) -> _Unit:
    body = "".join(buf)
    if body and not body.endswith("\n"):
        body += "\n"
    return _Unit(f"{opener}{body}{marker}\n", start, end, section)


def _align_forward(text: str, start: int) -> int:
    """Move ``start`` forward to the next sentence/word boundary, if any."""

    match = re.search(r"[。！？!?；;]\s*|\s+", text[start:])
    if match:
        return start + match.end()
    return start


def _overlap_units(previous: list[_Unit], overlap: int) -> list[_Unit]:
    """Return a trailing slice of ``previous`` totalling about ``overlap`` chars."""

    if overlap <= 0 or not previous:
        return []
    tail: list[_Unit] = []
    size = 0
    for unit in reversed(previous):
        added = len(unit.text) + (2 if tail else 0)
        if tail and size + added > overlap:
            break
        tail.insert(0, unit)
        size += added
        if size >= overlap:
            break
    if tail:
        return tail

    # A single unit is larger than the overlap budget: keep its tail, aligned
    # to a readable boundary.
    unit = previous[-1]
    start = max(0, len(unit.text) - overlap)
    start = _align_forward(unit.text, start)
    if start >= len(unit.text):
        return []
    fragment = unit.text[start:]
    return [_Unit(fragment, unit.start + start, unit.end, unit.section)]


def _pack(units: list[_Unit], chunk_size: int, overlap: int) -> list[list[_Unit]]:
    """Greedily group units into chunks, each ``<= chunk_size`` with overlap."""

    chunks: list[list[_Unit]] = []
    current: list[_Unit] = []
    current_len = 0

    def flush() -> None:
        nonlocal current, current_len
        if current:
            chunks.append(current)
            current = []
            current_len = 0

    for unit in units:
        if len(unit.text) > chunk_size:
            # _size_units should have prevented this; emit it alone as a guard.
            flush()
            chunks.append([unit])
            continue
        added = len(unit.text) + (2 if current else 0)
        if current and current_len + added > chunk_size:
            previous = current
            flush()
            current = _overlap_units(previous, overlap)
            current_len = sum(len(u.text) for u in current) + 2 * (len(current) - 1)
            while current and current_len + len(unit.text) + 2 > chunk_size:
                current.pop(0)
                current_len = sum(len(u.text) for u in current) + 2 * (len(current) - 1)
        current.append(unit)
        current_len += len(unit.text) + (2 if len(current) > 1 else 0)
    flush()
    return chunks


def _chunk(text: str, *, chunk_size: int, overlap: int, markdown: bool) -> list[Chunk]:
    _validate(chunk_size, overlap)
    if not text:
        return []
    source = _normalize(text)
    if not source.strip():
        return []

    lines = _LineIndex(source)
    units = _markdown_units(source) if markdown else _plain_units(source)
    units = _size_units(units, chunk_size, source)

    chunks: list[Chunk] = []
    for group in _pack(units, chunk_size, overlap):
        first = group[0]
        last = group[-1]
        content = "\n\n".join(unit.text for unit in group)
        chunks.append(
            Chunk(
                text=content,
                index=len(chunks),
                start_line=lines.line(first.start),
                end_line=lines.line(max(first.start, last.end - 1)),
                chunk_id=_chunk_id(len(chunks), content),
                section=first.section,
            )
        )
        if len(chunks) > _MAX_CHUNKS:
            raise ValueError(f"document exceeds the {_MAX_CHUNKS} chunk limit")
    return chunks


def chunk_text(text: str, chunk_size: int = 800, overlap: int = 120) -> list[Chunk]:
    """Split plain text into chunks, preferring paragraph and sentence boundaries."""

    return _chunk(text, chunk_size=chunk_size, overlap=overlap, markdown=False)


def chunk_markdown(text: str, chunk_size: int = 800, overlap: int = 120) -> list[Chunk]:
    """Split markdown into chunks, preserving heading context and code fences."""

    return _chunk(text, chunk_size=chunk_size, overlap=overlap, markdown=True)


def _make_chunk(
    index: int,
    text: str,
    start_line: int | None,
    end_line: int | None,
    section: tuple[str, ...] = (),
    metadata: dict[str, Any] | None = None,
) -> Chunk:
    return Chunk(
        text=text,
        index=index,
        start_line=start_line,
        end_line=end_line,
        chunk_id=_chunk_id(index, text),
        section=section,
        metadata=metadata or {},
    )


def chunk_json(text: str, chunk_size: int = 800, overlap: int = 0) -> list[Chunk]:
    """Split a JSON document, keeping each top-level field or array element whole.

    A document that fits within ``chunk_size`` is kept as a single chunk; larger
    documents are split at the top level so no field or element is ever cut in
    half. Each chunk records its ``json_path`` in ``metadata``. If the text is
    not valid JSON it falls back to :func:`chunk_text`.
    """

    _validate(chunk_size, overlap)
    if not text or not text.strip():
        return []
    try:
        value = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return chunk_text(text, chunk_size=chunk_size, overlap=overlap)

    formatted = json.dumps(value, ensure_ascii=False, indent=2)
    if len(formatted) <= chunk_size:
        return [_make_chunk(0, formatted, None, None, metadata={"json_path": "$"})]

    if isinstance(value, dict):
        items = [(f"$.{key}", {key: item}) for key, item in value.items()]
    elif isinstance(value, list):
        items = [(f"$[{index}]", item) for index, item in enumerate(value)]
    else:
        items = [("$", value)]

    chunks: list[Chunk] = []
    for json_path, item in items:
        chunks.append(
            _make_chunk(
                len(chunks),
                json.dumps(item, ensure_ascii=False, indent=2),
                None,
                None,
                metadata={"json_path": json_path},
            )
        )
    return chunks


def _render_csv_row(row: list[str]) -> str:
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="").writerow(row)
    return buffer.getvalue()


def chunk_csv(text: str, chunk_size: int = 800, overlap: int = 0) -> list[Chunk]:
    """Split CSV rows into chunks, repeating the header row in every chunk.

    Row boundaries are never crossed (an oversized single row is hard-split by
    characters). Each chunk records ``row_start`` / ``row_end`` in ``metadata``,
    and its line numbers equal those row numbers. Invalid CSV falls back to
    :func:`chunk_text`.
    """

    _validate(chunk_size, overlap)
    if not text or not text.strip():
        return []
    try:
        rows = list(csv.reader(io.StringIO(text)))
    except csv.Error:
        return chunk_text(text, chunk_size=chunk_size, overlap=overlap)
    if not rows:
        return []

    header = _render_csv_row(rows[0])
    header_len = len(header) + 1
    if header_len >= chunk_size:
        return chunk_text(text, chunk_size=chunk_size, overlap=overlap)

    chunks: list[Chunk] = []
    body_budget = chunk_size - header_len
    current: list[str] = []
    current_start = 2

    def flush(end_row: int) -> None:
        nonlocal current
        if not current:
            return
        chunks.append(
            _make_chunk(
                len(chunks),
                "\n".join([header, *current]),
                current_start,
                end_row,
                metadata={"row_start": current_start, "row_end": end_row},
            )
        )
        current = []

    for row_number, row in enumerate(rows[1:], start=2):
        rendered = _render_csv_row(row)
        if len(rendered) > body_budget:
            flush(row_number - 1)
            for offset in range(0, len(rendered), body_budget):
                part = rendered[offset : offset + body_budget]
                chunks.append(
                    _make_chunk(
                        len(chunks),
                        "\n".join([header, part]),
                        row_number,
                        row_number,
                        metadata={"row_start": row_number, "row_end": row_number},
                    )
                )
            current_start = row_number + 1
            continue
        if current and len(header) + 1 + len("\n".join(current)) + 1 + len(rendered) > chunk_size:
            flush(row_number - 1)
            current_start = row_number
        current.append(rendered)
    flush(len(rows) - 1)
    return chunks


def chunk_pr_files(files: list[dict[str, Any]], chunk_size: int = 1800) -> list[Chunk]:
    """Split PR file patches, tagging each chunk with its source ``filename``."""

    chunks: list[Chunk] = []
    for file in files:
        patch = file.get("patch") or ""
        filename = str(file.get("filename") or "patch.diff")
        for sub in chunk_text(patch, chunk_size=chunk_size, overlap=0):
            chunks.append(
                _make_chunk(
                    len(chunks),
                    sub.text,
                    sub.start_line,
                    sub.end_line,
                    metadata={"filename": filename, "chunk_index": sub.index},
                )
            )
    return chunks


def chunk_document(
    text: str,
    source_path: str = "document.txt",
    chunk_size: int = 800,
    overlap: int = 120,
) -> list[Chunk]:
    """Dispatch to a strategy based on the file extension of ``source_path``.

    * ``.csv`` → :func:`chunk_csv`
    * ``.json`` → :func:`chunk_json`
    * markdown suffixes (``.md`` / ``.mdx`` / ``.pdf`` / ``.docx``) → :func:`chunk_markdown`
    * anything else → :func:`chunk_text`
    """

    suffix = Path(source_path).suffix.lower()
    if suffix == ".csv":
        return chunk_csv(text, chunk_size=chunk_size, overlap=overlap)
    if suffix == ".json":
        return chunk_json(text, chunk_size=chunk_size, overlap=overlap)
    if suffix in _MARKDOWN_SUFFIXES:
        return chunk_markdown(text, chunk_size=chunk_size, overlap=overlap)
    return chunk_text(text, chunk_size=chunk_size, overlap=overlap)


def _line_windows(
    lines: list[str],
    start_line: int,
    end_line: int,
    max_chars: int,
    overlap_lines: int = 6,
) -> list[tuple[str, int, int]]:
    output: list[tuple[str, int, int]] = []
    cursor = max(0, start_line - 1)
    stop = min(len(lines), end_line)
    while cursor < stop:
        if len(lines[cursor]) > max_chars:
            for offset in range(0, len(lines[cursor]), max_chars):
                output.append((lines[cursor][offset : offset + max_chars], cursor + 1, cursor + 1))
            cursor += 1
            continue
        size = 0
        end = cursor
        while end < stop:
            line_size = len(lines[end]) + (1 if end > cursor else 0)
            if end > cursor and size + line_size > max_chars:
                break
            size += line_size
            end += 1
        if end > cursor:
            content = "\n".join(lines[cursor:end]).strip("\n")
            if content:
                output.append((content, cursor + 1, end))
        if end >= stop:
            break
        cursor = max(cursor + 1, end - overlap_lines)
    return output


def _python_regions(text: str, max_chars: int) -> list[tuple[int, int, str, str]]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return []
    lines = text.splitlines()
    regions: list[tuple[int, int, str, str]] = []
    cursor = 1

    def node_start(node: ast.AST) -> int:
        decorators = getattr(node, "decorator_list", []) or []
        positions = [getattr(node, "lineno", 1), *(getattr(item, "lineno", 1) for item in decorators)]
        return min(positions)

    def append_node(node: ast.AST, parent: str | None = None) -> None:
        start = node_start(node)
        end = int(getattr(node, "end_lineno", start) or start)
        name = str(getattr(node, "name", "module"))
        symbol = f"{parent}.{name}" if parent else name
        kind = "class" if isinstance(node, ast.ClassDef) else "function"
        if isinstance(node, ast.ClassDef) and len("\n".join(lines[start - 1 : end])) > max_chars:
            methods = [item for item in node.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))]
            if methods:
                method_cursor = start
                first_method = node_start(methods[0])
                if first_method > method_cursor:
                    regions.append((method_cursor, first_method - 1, symbol, "class_header"))
                for index, method in enumerate(methods):
                    method_start = node_start(method)
                    next_start = node_start(methods[index + 1]) if index + 1 < len(methods) else end + 1
                    regions.append((method_start, next_start - 1, f"{symbol}.{method.name}", "method"))
                return
        regions.append((start, end, symbol, kind))

    top_level = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    for node in top_level:
        start = node_start(node)
        end = int(getattr(node, "end_lineno", start) or start)
        if start > cursor:
            regions.append((cursor, start - 1, "module", "module"))
        append_node(node)
        cursor = max(cursor, end + 1)
    if cursor <= len(lines):
        regions.append((cursor, len(lines), "module", "module"))
    return [region for region in regions if region[0] <= region[1]]


def _generic_symbol(line: str, suffix: str) -> tuple[str, str] | None:
    if suffix in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}:
        patterns = [
            (
                re.compile(
                    r"^\s*(?:export\s+(?:default\s+)?)?(?:(?:async\s+)?function|class|interface|type|enum)\s+([A-Za-z_$][\w$]*)"
                ),
                "symbol",
            ),
            (
                re.compile(
                    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:function\b|\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)"
                ),
                "function",
            ),
        ]
    elif suffix == ".go":
        patterns = [(re.compile(r"^\s*(?:func\s+(?:\([^)]*\)\s*)?|type\s+)([A-Za-z_]\w*)"), "symbol")]
    elif suffix == ".rs":
        patterns = [(re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait|impl)\s+([A-Za-z_]\w*)"), "symbol")]
    elif suffix in {".java", ".kt", ".kts", ".cs", ".cpp", ".c", ".h", ".hpp", ".php", ".rb", ".swift", ".scala"}:
        patterns = [
            (
                re.compile(
                    r"^\s*(?:(?:public|private|protected|internal|static|final|abstract|sealed|data|open)\s+)*(?:class|interface|enum|struct|trait|record)\s+([A-Za-z_]\w*)"
                ),
                "type",
            )
        ]
    elif suffix == ".sql":
        patterns = [
            (re.compile(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE|TABLE|VIEW)\s+([\w.]+)", re.IGNORECASE), "sql_object")
        ]
    elif suffix in {".sh", ".bash", ".zsh", ".ps1"}:
        patterns = [(re.compile(r"^\s*(?:function\s+)?([A-Za-z_]\w*)\s*(?:\(\))?\s*\{"), "function")]
    else:
        patterns = []
    for pattern, kind in patterns:
        match = pattern.match(line)
        if match:
            return match.group(1), kind
    return None


def _generic_regions(text: str, suffix: str) -> list[tuple[int, int, str, str]]:
    lines = text.splitlines()
    starts: list[tuple[int, str, str]] = []
    for line_number, line in enumerate(lines, start=1):
        symbol = _generic_symbol(line, suffix)
        if symbol:
            starts.append((line_number, symbol[0], symbol[1]))
    if not starts:
        return [(1, len(lines), "module", "module")] if lines else []

    regions: list[tuple[int, int, str, str]] = []
    if starts[0][0] > 1:
        regions.append((1, starts[0][0] - 1, "module", "module"))
    for index, (start, name, kind) in enumerate(starts):
        end = starts[index + 1][0] - 1 if index + 1 < len(starts) else len(lines)
        regions.append((start, end, name, kind))
    return regions


def _language(path: str) -> str:
    suffix = Path(path).suffix.lower().lstrip(".")
    return suffix or Path(path).name.lower()


def chunk_code(text: str, path: str = "source.py", chunk_size: int = 1200) -> list[Chunk]:
    """Split source code on language-symbol boundaries.

    Python uses ``ast`` to find function/class/method boundaries; other languages
    use per-language regular expressions. Lines are then packed into chunks up to
    ``chunk_size`` with a small line overlap. Each chunk records ``symbol``,
    ``symbol_kind`` and ``language`` in ``metadata``. Markdown / JSON / CSV / plain
    text files are delegated to :func:`chunk_document`.
    """

    if chunk_size <= 0:
        raise ValueError("chunk_size must be greater than zero")
    source = _normalize(text)
    if not source.strip():
        return []
    suffix = Path(path).suffix.lower()
    language = _language(path)
    if suffix in _MARKDOWN_SUFFIXES | {".json", ".csv", ".txt"}:
        return chunk_document(source, path, chunk_size=chunk_size, overlap=0)

    lines = source.splitlines()
    regions = _python_regions(source, chunk_size) if suffix == ".py" else _generic_regions(source, suffix)
    if not regions:
        regions = [(1, len(lines), "module", "module")]

    chunks: list[Chunk] = []
    symbol_occurrences: dict[str, int] = {}
    for start_line, end_line, symbol, kind in regions:
        occurrence = symbol_occurrences.get(symbol, 0)
        symbol_occurrences[symbol] = occurrence + 1
        for part_index, (content, part_start, part_end) in enumerate(
            _line_windows(lines, start_line, end_line, max_chars=chunk_size)
        ):
            if not content.strip():
                continue
            chunks.append(
                _make_chunk(
                    len(chunks),
                    content,
                    part_start,
                    part_end,
                    metadata={
                        "symbol": symbol,
                        "symbol_kind": kind,
                        "language": language,
                        "symbol_occurrence": occurrence,
                        "chunk_type": "code_symbol" if symbol != "module" else "code_module",
                    },
                )
            )
    return chunks


if __name__ == "__main__":  # pragma: no cover
    sample = (
        "第一段介绍项目的整体架构。前端使用 Next.js，后端使用 FastAPI。\n\n"
        "第二段介绍数据存储。PostgreSQL 保存结构化数据，Milvus 保存向量。"
        "第三句继续说明存储层，这里会拆分成多个 chunk。"
    )
    for chunk in chunk_text(sample, chunk_size=60, overlap=15):
        print(f"[{chunk.index}] L{chunk.start_line}-{chunk.end_line} {chunk.chunk_id}")
        print(chunk.text)
        print("-" * 40)
