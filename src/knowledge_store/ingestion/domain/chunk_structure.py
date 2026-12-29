"""Passages that follow a document's structure (chunk@3).

Chosen with the document setting splitting = "structure" (reading.py). chunk@2 also cuts at headings; this one
adds what a document made mostly of short rules and tables needs:

- a heading with no text of its own leads the section below it, so the parent heading still shows
- a short section is folded into its neighbour, so no passage is a lone line
- a table stays whole under its heading while it fits
- a section or a table over the limit is split at paragraphs, rows or lines, and each later piece repeats the
  section's heading and the table's header rows, so it can be read alone
- a table row longer than the target, as when a whole policy sits in one cell, is cut before the bold labels in it

Text with no headings is packed like chunk@1. A passage is a contiguous slice of the document's text, plus the
repeated lines of a later piece; char_start and char_end are the slice.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from knowledge_store.ingestion.domain.chunk import MAX_CHARS, TARGET_CHARS, Passage, _hash

STRUCTURE_CHUNKER = "chunk@3"
MIN_CHARS = 300

_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+\S")
_FENCE = re.compile(r"^ {0,3}(```|~~~)")
_TABLE_ROW = re.compile(r"^\s*\|")
_TABLE_RULE = re.compile(r"^\s*+\|?\s*+:?-{3,}+:?\s*+(?:\|\s*+:?-{3,}+:?\s*+)*+\|?\s*+$")
_LABEL = re.compile(r"(?:(?<=\s\s)|(?<=\| ))\*\*(?=[^*\n]{2,100}\*\*\s\s)")  # a bold label that opens a part of a cell
_FRONT_MATTER_LINES = 80


@dataclass(frozen=True)
class _Block:
    kind: str  # "front", "heading", "table" or "text"
    start: int
    end: int


@dataclass
class _Section:
    head: str  # the section's own (last) heading line, empty before the first heading
    blocks: list[_Block] = field(default_factory=list)


def _front_matter_end(lines: list[str]) -> int:
    """The index of the line that closes a leading YAML front matter block, or -1."""
    if not lines or lines[0].lstrip("\ufeff").strip() != "---":
        return -1
    for j in range(1, min(len(lines), _FRONT_MATTER_LINES)):
        if lines[j].strip() in ("---", "..."):
            return j
    return -1


def _blocks(text: str) -> list[_Block]:
    lines = text.split("\n")
    starts, pos = [], 0
    for line in lines:
        starts.append(pos)
        pos += len(line) + 1
    out: list[_Block] = []
    first = 0
    if (fm := _front_matter_end(lines)) >= 0:
        out.append(_Block("front", 0, starts[fm] + len(lines[fm])))
        first = fm + 1
    kind, bstart, bend, in_fence = None, 0, 0, False

    def close() -> None:
        nonlocal kind
        if kind is not None:
            out.append(_Block(kind, bstart, bend))
            kind = None

    for i in range(first, len(lines)):
        line, start = lines[i], starts[i]
        end = start + len(line)
        if in_fence:  # a code block keeps its blank lines and its # lines
            bend = end
            in_fence = not _FENCE.match(line)
            continue
        if not line.strip():
            close()
        elif _FENCE.match(line):
            if kind != "text":
                close()
                kind, bstart = "text", start
            bend, in_fence = end, True
        elif _HEADING.match(line):
            close()
            out.append(_Block("heading", start, end))
        else:
            k = "table" if _TABLE_ROW.match(line) else "text"
            if kind != k:
                close()
                kind, bstart = k, start
            bend = end
    close()
    return out


def _sections(text: str, blocks: list[_Block]) -> list[_Section]:
    raw: list[_Section] = []
    for b in blocks:
        if b.kind == "heading":
            raw.append(_Section(text[b.start:b.end].strip(), [b]))
        elif raw:
            raw[-1].blocks.append(b)
        else:
            raw.append(_Section("", [b]))
    merged: list[_Section] = []
    carry: list[_Block] = []
    last: _Section | None = None
    for sec in raw:
        bare = (sec.head and len(sec.blocks) == 1) or (not sec.head and all(b.kind == "front" for b in sec.blocks))
        if bare:  # nothing of its own: it leads the section below
            carry += sec.blocks
            last = sec
            continue
        sec.blocks = carry + sec.blocks
        carry = []
        merged.append(sec)
    if carry and last is not None:
        merged.append(_Section(last.head, carry))
    return merged


def _level(sec: _Section) -> int:
    return len(sec.head) - len(sec.head.lstrip("#"))


def _span(sec: _Section) -> int:
    return sec.blocks[-1].end - sec.blocks[0].start


def _fold_small(sections: list[_Section], min_chars: int, target: int) -> list[_Section]:
    """Fold a section under min_chars into the next one at the same or a deeper level, else into the one before."""
    if min_chars <= 0:
        return sections
    forward: list[_Section] = []
    for sec in sections:
        prev = forward[-1] if forward else None
        if prev and _span(prev) < min_chars and _level(sec) >= _level(prev) and sec.blocks[-1].end - prev.blocks[0].start <= target:
            forward[-1] = _Section(prev.head, prev.blocks + sec.blocks)
        else:
            forward.append(sec)
    out: list[_Section] = []
    for sec in forward:
        prev = out[-1] if out else None
        if prev and _span(sec) < min_chars and _level(prev) <= _level(sec) and sec.blocks[-1].end - prev.blocks[0].start <= target:
            out[-1] = _Section(prev.head, prev.blocks + sec.blocks)
        else:
            out.append(sec)
    return out


def _split_span(text: str, s: int, e: int, max_chars: int) -> list[tuple[int, int]]:
    """Split a span at line boundaries, then at whitespace for a line that is still too long."""
    pieces, cur, pos = [], s, s
    while pos < e:
        nl = text.find("\n", pos, e)
        line_end = e if nl < 0 else nl
        if line_end - cur > max_chars and pos > cur:
            pieces.append((cur, pos - 1))
            cur = pos
        pos = line_end + 1
    pieces.append((cur, e))
    out = []
    for ps, pe in pieces:
        while pe - ps > max_chars:
            cut = text.rfind("  ", ps + max_chars // 2, ps + max_chars)  # a break inside a cell, before a plain space
            if cut < 0:
                cut = text.rfind(" ", ps, ps + max_chars)
            cut = cut if cut > ps else ps + max_chars
            out.append((ps, cut))
            ps = cut
        out.append((ps, pe))
    return out


def _row_units(text: str, s: int, e: int, prefix: str, max_chars: int) -> list[tuple[int, int, str]]:
    """A table row longer than the target, cut before each bold label. A part over the limit is cut again."""
    points = [s] + [m.start() for m in _LABEL.finditer(text, s, e) if m.start() > s] + [e]
    out: list[tuple[int, int, str]] = []
    for a, z in zip(points, points[1:]):
        if z - a > max_chars:
            out.extend((x, y, prefix) for x, y in _split_span(text, a, z, max_chars))
        else:
            out.append((a, z, prefix))
    return out


def _table_units(text: str, b: _Block, target: int, max_chars: int) -> list[tuple[int, int, str]]:
    """Rows packed up to the target. Every group after the first repeats the header rows."""
    rows, pos = [], b.start
    while pos <= b.end:
        nl = text.find("\n", pos, b.end)
        end = b.end if nl < 0 else nl
        rows.append((pos, end))
        pos = end + 1
    has_header = len(rows) >= 2 and _TABLE_RULE.match(text[rows[1][0]:rows[1][1]]) is not None
    header = "\n".join(text[a:z].strip() for a, z in rows[:2]) if has_header else ""
    groups: list[list[tuple[int, int]]] = []
    cur: list[tuple[int, int]] = []
    for r in rows:
        if cur and r[1] - cur[0][0] + (len(header) + 1 if groups else 0) > target:
            groups.append(cur)
            cur = []
        cur.append(r)
    groups.append(cur)
    out: list[tuple[int, int, str]] = []
    for gi, g in enumerate(groups):
        prefix = header if gi else ""
        if len(g) == 1 and g[0][1] - g[0][0] > target:  # one long row
            out.extend(_row_units(text, g[0][0], g[0][1], prefix, max_chars))
        else:   # a group of rows is never over the target
            out.append((g[0][0], g[-1][1], prefix))
    return out


def _units(text: str, b: _Block, target: int, max_chars: int) -> list[tuple[int, int, str]]:
    if b.end - b.start <= max_chars:
        return [(b.start, b.end, "")]
    if b.kind == "table":
        return _table_units(text, b, target, max_chars)
    return [(s, e, "") for s, e in _split_span(text, b.start, b.end, max_chars)]


def _section_pieces(text: str, sec: _Section, target: int, max_chars: int) -> list[tuple[str, str, int, int]]:
    """(heading prefix, table header prefix, start, end) for each passage of a section."""
    s0, e0 = sec.blocks[0].start, sec.blocks[-1].end
    if e0 - s0 <= max_chars:
        return [("", "", s0, e0)]
    pieces: list[list] = []
    cur: list | None = None
    for b in sec.blocks:
        for s, e, table_head in _units(text, b, target, max_chars):
            if table_head:  # a later part of a table stands alone
                if cur:
                    pieces.append(cur)
                    cur = None
                pieces.append([table_head, s, e])
            elif cur is None:
                cur = ["", s, e]
            elif e - cur[1] <= target:
                cur[2] = e
            else:
                pieces.append(cur)
                cur = ["", s, e]
    if cur:
        pieces.append(cur)
    out = []
    for i, (table_head, s, e) in enumerate(pieces):
        heading = sec.head if i and sec.head and not text[s:e].lstrip().startswith("#") else ""
        out.append((heading, table_head, s, e))
    return out


def chunk_structure(text: str, doc_id: str, target: int = TARGET_CHARS, max_chars: int = MAX_CHARS,
                   min_chars: int = MIN_CHARS) -> list[Passage]:
    passages: list[Passage] = []
    for sec in _fold_small(_sections(text, _blocks(text)), min_chars, target):
        for heading, table_head, s, e in _section_pieces(text, sec, target, max_chars):
            body = text[s:e].strip()
            if not body:
                continue
            full = "\n\n".join(p for p in (heading, "\n".join(p for p in (table_head, body) if p)) if p)
            h = _hash(full)
            seq = len(passages)
            passages.append(Passage(passage_id=f"{doc_id[:16]}-p{seq:03d}-{h[:10]}", doc_id=doc_id, seq=seq,
                                    char_start=s, char_end=e, content_hash=h, text=full))
    return passages
