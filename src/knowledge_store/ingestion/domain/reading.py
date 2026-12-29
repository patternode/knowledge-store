"""How a collection wants its documents read, and what a text states about itself.

The collection's "documents" setting chooses. Its defaults read a document as releases before it did.

    splitting     standard   cut at headings (chunk.py)
                  structure  keep tables whole and repeat headings (chunk_structure.py), and read HTML as Markdown
    front_matter  keep the key: value block at the top of a text as metadata, and take the title from it
    id_field      the front matter key that holds a document's own identifier
    link_pattern  a regular expression with one group that picks a document's identifier out of a link's address

Values are conformed like the text (conform/), so a date that can be read only one way is an ISO date. Anything that
stays doubtful is kept as written and reported as a check. The original is in bronze.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, fields

from knowledge_store.ingestion.domain.conform import conform

SPLITTING = ("standard", "structure")
MAX_LINES = 80  # a front matter block longer than this is not one
_NUMERIC_DATE = re.compile(r"\d{1,2}[/-]\d{1,2}[/-]\d{4}")
_VERSION = re.compile(r"v?\d+(\.\d+)*", re.IGNORECASE)
_MD_LINK = re.compile(r"\[([^\[\]\n]*)\]\(([^()\s]+)(?:\s+\"[^\"\n]*\")?\)")


@dataclass(frozen=True)
class Reading:
    splitting: str = "standard"
    front_matter: bool = False
    id_field: str = "id"
    link_pattern: str | None = None

    def __post_init__(self) -> None:
        if self.splitting not in SPLITTING:
            raise ValueError(f"documents.splitting is one of {', '.join(SPLITTING)}, not {self.splitting!r}")
        if self.link_pattern:
            compile_link_pattern(self.link_pattern)

    @classmethod
    def of(cls, settings: dict | None) -> "Reading":
        """From the settings' "documents" object. A key with no value takes its default."""
        given = {k: v for k, v in (settings or {}).items() if v is not None}
        unknown = set(given) - {f.name for f in fields(cls)}
        if unknown:
            raise ValueError(f"documents has no setting {min(unknown)!r}")
        return cls(**given)

    @property
    def structured(self) -> bool:
        return self.splitting == "structure"


def compile_link_pattern(pattern: str) -> re.Pattern:
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        raise ValueError(f"documents.link_pattern does not compile: {e}") from e
    if rx.groups != 1:
        raise ValueError("documents.link_pattern needs exactly one group, the identifier")
    return rx


def read_front_matter(text: str) -> dict[str, str]:
    """The key: value pairs of a block between --- lines at the start of the text, as written apart from the
    key's case and quotes around the value. {} when there is no such block."""
    lines = (text or "").lstrip("\ufeff").split("\n")
    if lines[0].strip() != "---":
        return {}
    out: dict[str, str] = {}
    for line in lines[1:MAX_LINES]:
        if line.strip() in ("---", "..."):
            return out
        key, sep, value = line.partition(":")
        key = key.strip().lower()
        if sep and key and not line[:1].isspace():
            out[key] = value.strip().strip("\"'").strip()
    return {}  # never closed, so not front matter


def front_matter(text: str, id_field: str = "id") -> tuple[dict[str, str | None], list[str]]:
    """The conformed front matter and the problems found in it. A blank value is None; the identifier stays as written."""
    out: dict[str, str | None] = {}
    checks: list[str] = []
    for key, value in read_front_matter(text).items():
        out[key] = (value if key == id_field.lower() else conform(value).text) or None
        if _NUMERIC_DATE.fullmatch(out[key] or ""):
            checks.append(f"{key}: {value} is not a date that can be read only one way")
    version = out.get("version")
    if version and not _VERSION.fullmatch(version):
        checks.append(f"version: {version} is not a number")
    return out, checks


def links(text: str, pattern: str, own: str | None = None) -> list[dict]:
    """The documents a Markdown text links to, itself left out: [{"id", "text", "count"}] in the order they first
    appear. text is the first link's label. Identifiers are compared without regard to case."""
    rx = compile_link_pattern(pattern)
    found: dict[str, dict] = {}
    for label, address in _MD_LINK.findall(text or ""):
        m = rx.search(address)
        if not m or not m.group(1) or (own and m.group(1).casefold() == own.casefold()):
            continue
        row = found.setdefault(m.group(1).casefold(), {"id": m.group(1), "text": label.strip(), "count": 0})
        row["count"] += 1
    return list(found.values())


def stated(text: str, reading: Reading) -> tuple[dict, list[str]]:
    """What the text says about itself, for the silver document's metadata, and the problems found. A key is there
    exactly when the collection asks for it, so an empty list of links means the text has none."""
    out: dict = {}
    fields_, checks = front_matter(text, reading.id_field) if reading.front_matter else ({}, [])
    if reading.front_matter:
        out["front_matter"] = fields_
    if reading.link_pattern:
        out["links"] = links(text, reading.link_pattern, fields_.get(reading.id_field.lower()))
    return out, checks
