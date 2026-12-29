"""Convert HTML into Markdown that keeps headings, lists, tables, links and emphasis.

Standard library only, on the HTMLParser tokeniser: it runs in linear time on a crafted input, and
nests without recursion. A table becomes a Markdown table with one row per line, so a passage never
splits a row and a model reads a row as one fact.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

_WS = re.compile(r"\s+")
_SKIP = {"script", "style", "noscript", "template"}
_HEAD_OK = {"title", "meta", "link", "base"} | _SKIP
_BLOCK = {"p", "div", "section", "article", "header", "footer", "main", "nav", "aside", "address", "figure",
          "figcaption", "form", "fieldset", "details", "summary", "dl", "dt", "dd", "caption", "center"}
_INLINE = {"b": "**", "strong": "**", "i": "*", "em": "*", "code": "`"}
_PREFIX_CELLS = {"$", "(", "($"}
_SUFFIX_CELLS = {"%", ")", "%)"}
_MAX_SPAN = 20


def _glue(cells: list[str]) -> list[str]:
    """Financial tables put "$" and "%" and parentheses in cells of their own; join them to their numbers."""
    out: list[str] = []
    for c in cells:
        if out and (c in _SUFFIX_CELLS or (out[-1] in _PREFIX_CELLS and c)):
            out[-1] += c
        else:
            out.append(c)
    return out


class _Converter(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.buf: list[str] = []
        self.nl, self.last, self.has = 2, "\n", False  # trailing newlines, last character, any content yet
        self.inline: list[tuple[str, int, str]] = []  # open emphasis and links: tag, buffer mark, closer
        self.frames: list[dict] = []  # saved outer buffers while a table cell or quote is collected
        self.cell_depth = 0
        self.lists: list[list] = []  # [kind, items so far, an item is open]
        self.tables: list[dict] = []
        self.pre = 0
        self.skip = 0
        self.in_head = False
        self.in_title = False
        self.title_done = False
        self.title_parts: list[str] = []

    # --- the output buffer -------------------------------------------------------------------

    def _emit(self, s: str) -> None:
        self.buf.append(s)
        body = s.rstrip("\n")
        self.nl = self.nl + len(s) if not body else len(s) - len(body)
        self.last = s[-1]
        if s.strip():
            self.has = True

    def _trim_spaces(self) -> None:
        while self.buf and self.buf[-1].endswith(" "):
            self.buf[-1] = self.buf[-1].rstrip(" ")
            if not self.buf[-1]:
                self.buf.pop()
        self._recount()

    def _recount(self) -> None:
        self.last = next((p[-1] for p in reversed(self.buf) if p), "\n")
        self.nl = 0
        for part in reversed(self.buf):
            body = part.rstrip("\n")
            self.nl += len(part) - len(body)
            if body:
                break

    def _break(self, n: int) -> None:
        if not self.has:
            return
        if self.last == " ":
            self._trim_spaces()
        if self.nl < n:
            self._emit("\n" * (n - self.nl))

    def _space(self) -> None:
        if self.has and self.last not in " \n":
            self._emit(" ")

    def _text(self, data: str) -> None:
        if self.pre:
            self._emit(data.replace("\xa0", " "))
            return
        s = _WS.sub(" ", data)
        if not s.strip():
            self._space()
            return
        if not self.has or self.last in " \n":
            s = s.lstrip()
        self._emit(s)

    def _soft(self) -> bool:
        """Inside a table cell or a list item, blocks run on as one line."""
        return self.cell_depth > 0 or bool(self.lists and self.lists[-1][2])

    # --- emphasis and links ------------------------------------------------------------------

    def _open(self, tag: str, opener: str, closer: str) -> None:
        self._emit(opener)
        self.inline.append((tag, len(self.buf), closer))

    def _close_one(self, mark: int, closer: str) -> None:
        had_space = self.last == " "
        self._trim_spaces()
        if len(self.buf) == mark:  # nothing between the opener and here: drop the opener
            self.buf.pop()
            self._recount()
        else:
            self._emit(closer)
        if had_space:
            self._space()

    def _close_inline(self, tag: str) -> None:
        for i in range(len(self.inline) - 1, -1, -1):
            if self.inline[i][0] == tag:
                while len(self.inline) > i:
                    _, mark, closer = self.inline.pop()
                    self._close_one(mark, closer)
                return

    def _close_all_inline(self) -> None:
        while self.inline:
            _, mark, closer = self.inline.pop()
            self._close_one(mark, closer)

    # --- frames: a table cell or a quote collects into its own buffer ------------------------

    def _push(self, kind: str, **extra) -> None:
        self.frames.append({"kind": kind, "buf": self.buf, "nl": self.nl, "last": self.last,
                            "has": self.has, "inline": self.inline, **extra})
        self.buf, self.nl, self.last, self.has, self.inline = [], 2, "\n", False, []

    def _pop(self) -> dict:
        f = self.frames.pop()
        self.buf, self.nl, self.last, self.has, self.inline = f["buf"], f["nl"], f["last"], f["has"], f["inline"]
        return f

    def _end_quote(self) -> None:
        self._close_all_inline()
        text = "".join(self.buf).strip("\n")
        self._pop()
        if text:
            self._break(2)
            self._emit("\n".join(("> " + line).rstrip() for line in text.split("\n")))
            self._break(2)

    # --- tables ------------------------------------------------------------------------------

    def _end_cell(self, force: bool = False) -> None:
        if not self.frames or self.frames[-1]["kind"] != "cell":
            return
        top = self.frames[-1]
        if not force and (not self.tables or top["table"] is not self.tables[-1]):
            return
        self._close_all_inline()
        text = " ".join("".join(self.buf).split()).replace("|", "\\|")
        self._pop()
        self.cell_depth -= 1
        row = top["table"]["row"]
        row.append((text, top["header"]))
        row.extend(("", top["header"]) for _ in range(top["span"] - 1))

    def _end_row(self) -> None:
        if not self.tables:
            return
        table = self.tables[-1]
        row = table["row"]
        if row is not None:
            table["rows"].append((_glue([t for t, _ in row]), bool(row) and all(h for _, h in row)))
            table["row"] = None

    def _finish_table(self) -> None:
        self._end_cell()
        self._end_row()
        table = self.tables.pop()
        rows = [r for r in table["rows"] if any(r[0])]
        if not rows:
            return
        if self.tables:  # a table inside a cell reads as a line of text
            self._text(" " + " ; ".join(" ".join(c for c in cells if c) for cells, _ in rows) + " ")
            return
        width = max(len(cells) for cells, _ in rows)
        padded = [cells + [""] * (width - len(cells)) for cells, _ in rows]
        head, body = (padded[0], padded[1:]) if rows[0][1] else ([""] * width, padded)
        lines = ["| " + " | ".join(head) + " |", "| " + " | ".join(["---"] * width) + " |"]
        lines += ["| " + " | ".join(cells) + " |" for cells in body]
        self._break(2)
        self._emit("\n".join(lines))
        self._break(2)

    # --- the tokeniser's events --------------------------------------------------------------

    def handle_starttag(self, tag, attrs):
        if self.skip:
            if tag in _SKIP:
                self.skip += 1
            return
        if self.in_title:
            self.in_title, self.title_done = False, True
        if self.in_head and tag not in _HEAD_OK and tag != "head":
            self.in_head = False
        a = dict(attrs)
        if tag in _SKIP:
            self.skip += 1
        elif tag == "title":
            if not self.title_done:
                self.in_title = True
        elif tag == "head":
            self.in_head = True
        elif tag == "body":
            self.in_head = False
        elif len(tag) == 2 and tag[0] == "h" and tag[1] in "123456":
            if self._soft():
                self._space()
            else:
                self._break(2)
                self._emit("#" * int(tag[1]) + " ")
        elif tag in _BLOCK:
            self._space() if self._soft() else self._break(2)
        elif tag == "br":
            if self.pre or not self._soft():
                self._trim_spaces()
                if self.has:
                    self._emit("\n")
            else:
                self._space()
        elif tag == "hr":
            if not self._soft():
                self._break(2)
                self._emit("---")
                self._break(2)
        elif tag == "pre":
            if not self._soft():
                self._break(2)
                self._emit("```\n")
                self.pre += 1
        elif tag == "blockquote":
            if not self._soft():
                self._push("quote")
        elif tag in _INLINE:
            if not self.pre:
                self._open(tag, _INLINE[tag], _INLINE[tag])
        elif tag == "a":
            href = (a.get("href") or "").strip()
            if href and not href.startswith("#") and not href.lower().startswith("javascript:") and not self.pre:
                self._open("a", "[", "](" + href.replace(" ", "%20").replace(")", "%29") + ")")
        elif tag == "img":
            if (a.get("alt") or "").strip():
                self._text(a["alt"])
        elif tag in ("ul", "ol"):
            if self.cell_depth:
                self._space()
            else:
                self._break(1 if self.lists else 2)
            self.lists.append([tag, 0, False])
        elif tag == "li":
            kind = self.lists[-1][0] if self.lists else "ul"
            if self.lists:
                self.lists[-1][1] += 1
                self.lists[-1][2] = True
            count = self.lists[-1][1] if self.lists else 0
            marker = "- " if kind == "ul" else f"{count}. "
            if self.cell_depth:
                self._space()
                self._emit(marker)
            else:
                self._break(1)
                self._emit("  " * max(0, len(self.lists) - 1) + marker)
        elif tag == "table":
            self.tables.append({"rows": [], "row": None})
        elif tag == "tr":
            self._ensure_table()
            self._end_cell()
            self._end_row()
            self.tables[-1]["row"] = []
        elif tag in ("td", "th"):
            self._ensure_table()
            self._end_cell()
            table = self.tables[-1]
            if table["row"] is None:
                table["row"] = []
            span = 1
            if (a.get("colspan") or "").isdigit():
                span = min(max(int(a["colspan"]), 1), _MAX_SPAN)
            self._push("cell", table=table, header=tag == "th", span=span)
            self.cell_depth += 1

    def _ensure_table(self) -> None:
        if not self.tables:
            self.tables.append({"rows": [], "row": None})

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if self.skip:
            if tag in _SKIP:
                self.skip -= 1
            return
        if tag == "title":
            self.in_title, self.title_done = False, True
        elif tag == "head":
            self.in_head = False
        elif len(tag) == 2 and tag[0] == "h" and tag[1] in "123456":
            self._close_all_inline()
            self._space() if self._soft() else self._break(2)
        elif tag in _BLOCK:
            self._space() if self._soft() else self._break(2)
        elif tag == "pre":
            if self.pre:
                self.pre -= 1
                if self.last != "\n":
                    self._emit("\n")
                self._emit("```")
                self._break(2)
        elif tag == "blockquote":
            if self.frames and self.frames[-1]["kind"] == "quote":
                self._end_quote()
        elif tag in _INLINE or tag == "a":
            self._close_inline(tag)
        elif tag in ("ul", "ol"):
            if self.lists:
                self.lists.pop()
            if self.cell_depth:
                self._space()
            else:
                self._break(1 if self.lists else 2)
        elif tag == "li":
            if self.lists:
                self.lists[-1][2] = False
            if not self.cell_depth:
                self._break(1)
        elif tag in ("td", "th"):
            self._end_cell()
        elif tag == "tr":
            self._end_cell()
            self._end_row()
        elif tag == "table":
            if self.tables:
                self._finish_table()

    def handle_data(self, data):
        if self.skip:
            return
        if self.in_title:
            self.title_parts.append(data)
            return
        if self.in_head:
            if not data.strip():
                return
            self.in_head = False
        self._text(data)

    # --- the result --------------------------------------------------------------------------

    def title(self) -> str | None:
        return " ".join("".join(self.title_parts).split()) or None

    def markdown(self) -> str:
        while self.frames or self.tables:
            if self.frames and self.frames[-1]["kind"] == "cell":
                self._end_cell(force=True)
            elif self.frames:
                self._end_quote()
            else:
                self._finish_table()
        self._close_all_inline()
        text = "".join(self.buf)
        text = "\n".join(line.rstrip() for line in text.split("\n"))
        return re.sub(r"\n{3,}", "\n\n", text).strip()


_TITLE_OPEN = re.compile(r"<title(?=[\s/>])", re.I)
_TITLE_CLOSE = re.compile(r"</title", re.I)


def _close_title(raw: str) -> str:
    """Newer tokenisers read a title as plain text up to its end tag, so an unclosed one would swallow the body:
    end it at the first tag that follows. Each step is one forward pass, so crafted input stays linear."""
    m = _TITLE_OPEN.search(raw)
    if not m:
        return raw
    gt = raw.find(">", m.end())
    if gt < 0 or _TITLE_CLOSE.search(raw, gt):
        return raw
    n = raw.find("<", gt)
    return raw if n < 0 else raw[:n] + "</title>" + raw[n:]


def html_title_and_markdown(raw: str) -> tuple[str | None, str]:
    """The <title> (whitespace collapsed, None if absent or empty) and the body as Markdown."""
    c = _Converter()
    c.feed(_close_title(raw))
    c.close()
    return c.title(), c.markdown()
