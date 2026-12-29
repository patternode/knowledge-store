"""Refine: bronze -> silver. Parse, conform, section, then chunk into passages.

A document is refined once; the silver document's presence is the marker. A parser,
conformer or chunker upgrade is applied by --reparse, deliberately, because new passage
ids mean the document's gold facts cite passages that no longer exist and it must be
re-extracted.

Conformance is generic. It rewrites dates, times, time periods, numbers and information
sizes into one form and does not consult an ontology. The bronze bytes stay as uploaded.
"""

from __future__ import annotations

from collections.abc import Collection

import json
import logging

from knowledge_store.platform_services import layout
from knowledge_store.ingestion.domain.parsing import UnsupportedFormat, parse
from knowledge_store.ingestion.domain.chunk import Passage
from knowledge_store.ingestion.domain.reading import Reading, stated
from knowledge_store.ingestion.domain.steps import silver_body
from knowledge_store.platform_services import Store, get_if_present, put_json, withdrawals
from knowledge_store.ingestion.slices.ingest import bronze_objects

log = logging.getLogger("refine")

MIN_TEXT_CHARS = 40


def reading_of(lake: Store) -> Reading:
    """How the collection's settings say its documents are read."""
    return Reading.of(json.loads(get_if_present(lake, layout.CONFIG_SETTINGS) or b"{}").get("documents"))


def refine_one(lake: Store, meta: dict, reading: Reading = Reading()) -> dict:
    doc_id = meta["doc_id"]
    data = lake.get(meta["content_key"])
    try:
        res = parse(data, meta["ext"], meta.get("content_type"), structure=reading.structured)
    except UnsupportedFormat as e:
        return {"doc_id": doc_id, "status": "unsupported", "reason": str(e)}
    except Exception as e:  # a malformed file is recorded, not fatal
        return {"doc_id": doc_id, "status": "parse_failed", "reason": repr(e)[:500]}
    body = silver_body(res, doc_id, structure=reading.structured)
    if len(body.text.strip()) < MIN_TEXT_CHARS:
        return {"doc_id": doc_id, "status": "empty", "reason": f"under {MIN_TEXT_CHARS} characters of text"}
    lake.put(layout.passages_key(doc_id),
             "\n".join(json.dumps(p.to_dict()) for p in body.passages).encode(), "application/x-ndjson")
    said, checks = stated(res.text, reading)
    meta_out = {**meta.get("metadata", {}), **res.metadata, **said}
    if body.rules:
        meta_out["conform"] = [dict(rule) for rule in body.rules]
    doc = {
        "doc_id": doc_id, "title": (said.get("front_matter") or {}).get("title") or body.title or meta.get("name"), "source": meta["source"],
        "scope": meta.get("scope", "public"), "source_uri": meta.get("source_uri"),
        "name": meta.get("name"), "metadata": meta_out,
        "parser": res.parser, "conformer": body.conformer, "chunker": body.chunker,
        "chars": len(body.text), "passages": len(body.passages), "text": body.text,
        **({"checks": checks} if checks else {}),
    }
    put_json(lake, layout.doc_key(doc_id), doc)  # written last: its presence marks the document refined
    return {"doc_id": doc_id, "status": "refined", "passages": len(body.passages)}


def admits(approved: dict[str, str] | None, doc_id: str, scope: str) -> bool:
    """Whether the approved corpus covers a document at the scope bronze gives it now. One approved as private
    has not been approved as public. approved is None where no approval is required (snapshot.gate)."""
    return approved is None or (doc_id in approved and not (scope == "public" and approved[doc_id] != "public"))


def rescope_documents(lake: Store, objects: dict[str, dict], approved: dict[str, str] | None = None) -> list[dict]:
    """Give each refined document the scope its bronze object has now, without parsing it again. A document
    waits to be made public until the approval covers it; it never waits to be made private."""
    rows = []
    for doc_id, meta in objects.items():
        if not lake.exists(layout.doc_key(doc_id)):
            continue
        doc, scope = load_doc(lake, doc_id), meta.get("scope", "public")
        if doc.get("scope", "public") != scope and (scope != "public" or admits(approved, doc_id, scope)):
            put_json(lake, layout.doc_key(doc_id), {**doc, "scope": scope})
            rows.append({"doc_id": doc_id, "status": "rescoped", "scope": scope})
    return rows


def refine_all(lake: Store, *, reparse: bool = False, limit: int | None = None,
               mapped: Collection[str] = (), doc_ids: Collection[str] | None = None,
               approved: dict[str, str] | None = None, should_stop=None) -> list[dict]:
    """Parse every bronze object not yet refined. mapped names the documents a table mapping
    claims (Extraction's mapped_doc_ids): they are tables, not documents, and are skipped. The
    caller supplies them, so Ingestion does not depend on Extraction. While a change of scope is on
    its way (layout.RESCOPE), the documents already refined take their new scope first. doc_ids limits
    the run to those documents. approved is the corpus as approved, when the collection requires it: a
    document it does not cover stays in bronze. should_stop, once true, ends the pass before the next
    document; what was parsed stays."""
    reading = reading_of(lake)   # a setting that cannot be read fails before any document is touched
    mapped = set(mapped)
    objects = bronze_objects(lake)
    rescoped = rescope_documents(lake, objects, approved) if lake.exists(layout.RESCOPE) else []
    rows: list[dict] = []
    if doc_ids is not None:
        unknown = set(doc_ids) - set(objects)
        if unknown:
            raise ValueError(f"no bronze document {min(unknown)!r}")
        objects = {d: m for d, m in objects.items() if d in set(doc_ids)}
    for doc_id, meta in objects.items():
        if (limit is not None and len(rows) >= limit) or (should_stop and should_stop()):
            break
        if doc_id in mapped:
            if not lake.exists(layout.skipped_key(doc_id)):
                row = {"doc_id": doc_id, "status": "mapped", "reason": "a mapping names this file, so it is a table, not a document"}
                put_json(lake, layout.skipped_key(doc_id), row)
                rows.append(row)
            continue
        if not reparse and (lake.exists(layout.doc_key(doc_id)) or lake.exists(layout.skipped_key(doc_id))):
            continue
        if not admits(approved, doc_id, meta.get("scope", "public")):
            continue
        row = refine_one(lake, meta, reading)
        rows.append(row)
        if row["status"] == "refined":
            if reparse:
                lake.delete(layout.skipped_key(doc_id))   # no stale reason stays behind a parse that now works
        else:
            put_json(lake, layout.skipped_key(doc_id), row)
            log.info("%s: %s (%s)", doc_id[:12], row["status"], row.get("reason"))
    return rescoped + rows


def describe_documents(lake: Store, *, apply: bool = False) -> list[dict]:
    """Bring what refined documents say about themselves (domain/reading.py) up to the collection's settings, from
    their bronze files. Passages, titles' embeddings and facts stay as they are, as only the title, metadata and
    checks can change. A document whose file now reads as other text is reported and left for a reparse.
    Without apply nothing is written. A row's status is described (would_describe without apply), unchanged,
    text_differs, no_bronze or parse_failed."""
    reading, bronze, rows = reading_of(lake), bronze_objects(lake), []
    for doc_id in silver_doc_ids(lake):
        doc, meta = load_doc(lake, doc_id), bronze.get(doc_id)
        if meta is None:
            rows.append({"doc_id": doc_id, "status": "no_bronze"})
            continue
        try:
            res = parse(lake.get(meta["content_key"]), meta["ext"], meta.get("content_type"),
                        structure=doc.get("parser") == "html@2")
            body = silver_body(res, doc_id)
        except Exception as e:  # one bad file never stops the pass
            rows.append({"doc_id": doc_id, "status": "parse_failed", "reason": repr(e)[:300]})
            continue
        if body.text != doc.get("text"):
            rows.append({"doc_id": doc_id, "status": "text_differs"})
            continue
        said, checks = stated(res.text, reading)
        kept = {k: v for k, v in (doc.get("metadata") or {}).items() if k not in ("front_matter", "links")}
        new = {k: v for k, v in doc.items() if k != "checks"} | {
            "title": (said.get("front_matter") or {}).get("title") or body.title or doc.get("name"),
            "metadata": {**kept, **said}, **({"checks": checks} if checks else {})}
        if new == doc:
            rows.append({"doc_id": doc_id, "status": "unchanged", "checks": checks})
            continue
        if apply:
            put_json(lake, layout.doc_key(doc_id), new)
        rows.append({"doc_id": doc_id, "status": "described" if apply else "would_describe", "checks": checks})
    return rows


def silver_doc_ids(lake: Store) -> list[str]:
    """The refined documents in use: a withdrawn one is left out, so every later stage leaves it out too."""
    gone = withdrawals.ids(lake)
    return [d for d in (layout.doc_id_from_key(k) for k in lake.list(layout.SILVER_DOCS + "/") if k.endswith(".json"))
            if d not in gone]


def load_doc(lake: Store, doc_id: str) -> dict:
    return json.loads(lake.get(layout.doc_key(doc_id)))


def load_passages(lake: Store, doc_id: str) -> list[Passage]:
    body = lake.get(layout.passages_key(doc_id)).decode()
    return [Passage.from_dict(json.loads(line)) for line in body.splitlines() if line.strip()]
