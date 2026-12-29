"""Remap citations: point the facts in the stored gold graphs at the passages silver holds now.

A passage id is the document id, the passage's place and a hash of its text, so cutting a document's passages again
(a reparse with another chunker) gives new ids, and a graph extracted before cites passages silver no longer holds.
Where the document's text is unchanged, each old passage is cut again from the silver text by the chunker that made
it, and its citations move to the current passages whose span overlaps it. When an old passage overlaps
several, a fact keeps the ones that state its value or names, or all of them when none does. The facts themselves are
unchanged: only what they cite, and the passage nodes that describe it.

plan() reads and writes nothing; apply() writes the graphs and extraction records plan() changed. A cited id that no
chunker reproduces from the silver text is left as it is and reported.

reparse() is the only way a document is cut into passages again: it parses, then remaps in the same step, and keeps the
old passages of a document it cannot remap. Passages held before a reparse that changed the text (a parser or conformer
change) are matched to the new ones by the lines they share, since their offsets point into the old text.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from urllib.parse import unquote

from rdflib import RDF, RDFS, XSD, Dataset, Literal, URIRef
from rdflib.namespace import SKOS

from knowledge_store.extraction.domain.rdf import to_nquads
from knowledge_store.ingestion import Passage, load_doc, load_passages, recuts, refine_all, silver_index
from knowledge_store.ontology import KL, versions
from knowledge_store.platform_services import Store, layout, put_json

_PASSAGE = "/passage/"
_CITED = re.compile(r"<([^<>\s]*" + re.escape(_PASSAGE) + r"([^<>\s/]+))>")
MAX_REPORTED = 50


@dataclass
class Plan:
    version: str | None
    documents: int = 0
    citations: int = 0
    kept_several: int = 0
    stale: list[dict] = field(default_factory=list)
    writes: dict[str, bytes] = field(default_factory=dict)
    records: dict[str, dict] = field(default_factory=dict)
    changes: list[tuple[str, str, bytes, bytes]] = field(default_factory=list)  # (version, document, graph before, after)

    def report(self) -> dict:
        unresolved = [s for s in self.stale if s["unresolved"]]
        return {"version": self.version, "documents": self.documents, "documents_citing_missing": len(self.stale),
                "graphs_changed": len(self.writes), "extraction_records_changed": len(self.records),
                "citations_remapped": self.citations, "citations_kept_several": self.kept_several,
                "ids_missing": sum(s["missing"] for s in self.stale),
                "ids_remapped": sum(s["remapped"] for s in self.stale),
                "ids_unresolved": sum(len(s["unresolved"]) for s in self.stale),
                "unresolved": [{**s, "unresolved": s["unresolved"][:5]} for s in unresolved[:MAX_REPORTED]]}


def _norm(s: str) -> str:
    return " ".join(str(s).casefold().split())


def _narrow(groups: list[list[str]], candidates: list[Passage]) -> list[Passage]:
    """The candidates that state the first group of words any of them states, or all of them."""
    if len(candidates) == 1:
        return candidates
    for words in groups:
        words = [w for w in map(_norm, words) if w]
        hit = [q for q in candidates if any(w in _norm(q.text) for w in words)]
        if hit:
            return hit
    return candidates


def _cited(data: bytes) -> set[str]:
    return {unquote(m.group(2)) for m in _CITED.finditer(layout.without_links(data).decode())}


def _old_passages(lake: Store, doc_id: str, missing: set[str]) -> dict[str, Passage]:
    """The missing ids any registered chunker makes again from the document's silver text."""
    doc = load_doc(lake, doc_id)
    return {p.passage_id: p for p in recuts(doc.get("text") or "", doc_id, doc.get("parser") or "")
            if p.passage_id in missing}


def _overlapping(old: Passage, current: list[Passage]) -> list[Passage]:
    return [q for q in current if q.char_start < old.char_end and old.char_start < q.char_end]


MIN_LINE = 20  # a shorter line (a heading, a table rule) is too common to say two passages hold the same text


def _sharing(old: Passage, current: list[Passage]) -> list[Passage]:
    """The current passages that hold a line of the old one: for a passage cut from text that has changed since (a
    parser change), whose offsets say nothing about the current text."""
    lines = {n for n in map(_norm, old.text.splitlines()) if len(n) >= MIN_LINE} or {_norm(old.text)} - {""}
    return [q for q in current if any(n in _norm(q.text) for n in lines)]


def _labels(g, node) -> list[str]:
    if node is None:
        return []
    return [str(x) for p in (RDFS.label, SKOS.altLabel) for x in g.objects(node, p)]


def _groups(g, s, p) -> list[list[str]]:
    """The words a citation's subject is stated in: a fact's value or object first, then its subject."""
    if p == KL.extractedFrom:
        return [_object_words(g, g.value(s, RDF.object)), _labels(g, g.value(s, RDF.subject))]
    return [_labels(g, s)]


def _object_words(g, o) -> list[str]:
    if isinstance(o, Literal):
        return [str(o)]
    return _labels(g, o)


def _stale_nodes(g, mapping: dict[str, list[Passage]]) -> dict[URIRef, str]:
    """passage node -> its id, for each passage the graph cites that mapping moves."""
    out = {}
    for node in set(g.all_nodes()):
        if isinstance(node, URIRef) and _PASSAGE in str(node):
            pid = unquote(str(node).split(_PASSAGE, 1)[1])
            if pid in mapping:
                out[node] = pid
    return out


def _move_citations(g, node: URIRef, base: str, candidates: list[Passage], p: Plan) -> dict[str, Passage]:
    """Point every citation of node at the candidates that state it; the passages now cited."""
    used: dict[str, Passage] = {}
    for s, pred in set(g.subject_predicates(node)):
        keep = _narrow(_groups(g, s, pred), candidates)
        g.remove((s, pred, node))
        for q in keep:
            g.add((s, pred, URIRef(base + q.passage_id)))
            used[q.passage_id] = q
        p.citations += 1
        p.kept_several += len(keep) > 1
    return used


def _describe(g, q: Passage, base: str, doc) -> None:
    new = URIRef(base + q.passage_id)
    g.add((new, RDF.type, KL.Passage))
    if doc is not None:
        g.add((new, KL.partOf, doc))
    g.set((new, KL.seq, Literal(q.seq, datatype=XSD.integer)))
    g.set((new, KL.contentHash, Literal(q.content_hash)))


def _rewrite_graph(data: bytes, mapping: dict[str, list[Passage]], p: Plan) -> bytes:
    ds = Dataset()
    ds.parse(data=layout.without_links(data).decode(), format="nquads")   # links are made again when gold is projected
    g = next(c for c in ds.graphs() if len(c))
    for node, pid in _stale_nodes(g, mapping).items():
        base = str(node).split(_PASSAGE, 1)[0] + _PASSAGE
        doc = g.value(node, KL.partOf)
        used = _move_citations(g, node, base, mapping[pid], p)
        g.remove((node, None, None))
        for q in used.values():
            _describe(g, q, base, doc)
    return to_nquads(g, g.identifier)


def _cites_any(result: dict, mapping: dict[str, list[Passage]]) -> bool:
    items = [*(result.get("entities") or []), *(result.get("attributes") or []), *(result.get("relations") or [])]
    return any(pid in mapping for item in items for pid in item.get("passage_ids") or [])


def _move(item: dict, groups: list[list[str]], mapping: dict[str, list[Passage]]) -> None:
    moved = []
    for pid in item.get("passage_ids") or []:
        moved += [q.passage_id for q in _narrow(groups, mapping[pid])] if pid in mapping else [pid]
    item["passage_ids"] = list(dict.fromkeys(moved))


def _rewrite_record(rec: dict, mapping: dict[str, list[Passage]]) -> dict | None:
    """The extraction record with its result's citations moved, or None when it cites none of the old ids."""
    if not _cites_any(rec.get("result") or {}, mapping):
        return None
    out = copy.deepcopy(rec)
    result = out["result"]
    names = {ref: [v.get("name") or ""] for ref, v in (out.get("reused") or {}).items()}
    names |= {e["ref"]: [e["name"], *(e.get("aliases") or [])] for e in result.get("entities") or [] if "ref" in e}
    for e in result.get("entities") or []:
        _move(e, [[e.get("name") or "", *(e.get("aliases") or [])]], mapping)
    for a in result.get("attributes") or []:
        _move(a, [[str(a.get("value", ""))], names.get(a.get("entity"), [])], mapping)
    for r in result.get("relations") or []:
        _move(r, [names.get(r.get("object"), []), names.get(r.get("subject"), [])], mapping)
    return out


def _mapping(lake: Store, doc_id: str, missing: set[str], current: list[Passage],
             before: tuple[str, list[Passage]] | None) -> dict[str, list[Passage]]:
    """Each missing id -> the current passages that hold its text."""
    old_text, kept = before or ("", [])
    text = load_doc(lake, doc_id).get("text") if current and lake.exists(layout.doc_key(doc_id)) else None
    cut = _old_passages(lake, doc_id, missing) if text is not None else {}
    held_before = {q.passage_id: q for q in kept if q.passage_id in missing and q.passage_id not in cut}
    # a passage held before a reparse that changed the text has offsets into the old text, so it is matched by its lines
    match = _overlapping if old_text == text else _sharing
    mapping = {pid: hit for pid, q in cut.items() if (hit := _overlapping(q, current))}
    return mapping | {pid: hit for pid, q in held_before.items() if (hit := match(q, current))}


def _plan_writes(lake: Store, p: Plan, doc_id: str, graphs: dict[str, bytes], mapping: dict[str, list[Passage]]) -> None:
    for v, data in graphs.items():
        if not _cited(data) & mapping.keys():
            continue
        key = layout.graph_key(v, doc_id)
        p.writes[key] = _rewrite_graph(data, mapping, p)
        p.changes.append((v, doc_id, data, p.writes[key]))
        rec_key = layout.extraction_key(v, doc_id)
        rec = _rewrite_record(json.loads(lake.get(rec_key)), mapping) if lake.exists(rec_key) else None
        if rec is not None:
            p.records[rec_key] = rec


def _plan_document(lake: Store, p: Plan, doc_id: str, held: list[str], before: tuple[str, list[Passage]] | None) -> None:
    graphs = {v: lake.get(layout.graph_key(v, doc_id)) for v in held}
    current = load_passages(lake, doc_id) if lake.exists(layout.passages_key(doc_id)) else []
    missing = set().union(*map(_cited, graphs.values())) - {q.passage_id for q in current}
    if not missing:
        return
    mapping = _mapping(lake, doc_id, missing, current, before)
    p.stale.append({"doc_id": doc_id, "missing": len(missing), "remapped": len(mapping),
                    "unresolved": sorted(missing - set(mapping))})
    if mapping:
        _plan_writes(lake, p, doc_id, graphs, mapping)


def plan(lake: Store, version: str | None = None, doc_ids: Collection[str] | None = None,
         before: dict[str, tuple[str, list[Passage]]] | None = None) -> Plan:
    """before: document -> (its silver text, its passages) before a reparse, for passages no chunker cuts again from
    the text it holds now."""
    version = version or versions.active_version(lake)
    p = Plan(version=version)
    if not version:
        return p
    held: dict[str, list[str]] = {}
    for v in versions.chain(lake, version):
        for key in lake.list(layout.gold_prefix(v) + "/graph/"):
            doc_id = layout.doc_id_from_key(key)
            if key.endswith(".nq") and (doc_ids is None or doc_id in doc_ids):
                held.setdefault(doc_id, []).append(v)
    for doc_id in sorted(held):
        p.documents += 1
        _plan_document(lake, p, doc_id, held[doc_id], (before or {}).get(doc_id))
    return p


def apply(lake: Store, p: Plan) -> int:
    for key, data in p.writes.items():
        lake.put(key, data, "application/n-quads")
    for key, rec in p.records.items():
        put_json(lake, key, rec)
    return len(p.writes)


def _readable(body: bytes) -> list[Passage]:
    """The passages in a passages file; a line that is not one is no evidence to match from, so it is skipped."""
    out = []
    for line in body.decode().splitlines():
        try:
            out.append(Passage.from_dict(json.loads(line)))
        except (ValueError, KeyError, TypeError):
            continue
    return out


def reparse(lake: Store, doc_ids: Collection[str] | None = None, **refine) -> tuple[list[dict], Plan]:
    """Parse documents again (refine_all with reparse) and point their stored facts at the new passages in the same
    step, so silver and gold never disagree after a reparse. A document whose citations cannot all be mapped keeps its
    old passages and silver document, and its row says so (status "kept")."""
    ids = list(doc_ids) if doc_ids is not None else sorted(silver_index(lake)[0])   # a withdrawn document's facts too
    saved = {d: (lake.get(layout.doc_key(d)), lake.get(layout.passages_key(d))) for d in ids
             if lake.exists(layout.doc_key(d)) and lake.exists(layout.passages_key(d))}
    rows = refine_all(lake, reparse=True, doc_ids=doc_ids, **refine)
    changed = {r["doc_id"] for r in rows if r["status"] == "refined" and r["doc_id"] in saved
               and lake.get(layout.passages_key(r["doc_id"])) != saved[r["doc_id"]][1]}
    before = {d: (json.loads(saved[d][0]).get("text") or "", _readable(saved[d][1])) for d in changed}
    p = plan(lake, doc_ids=changed, before=before)
    unmapped = {s["doc_id"]: len(s["unresolved"]) for s in p.stale if s["unresolved"]}
    for d in unmapped:
        lake.put(layout.doc_key(d), saved[d][0], "application/json")
        lake.put(layout.passages_key(d), saved[d][1], "application/x-ndjson")
    if unmapped:
        p = plan(lake, doc_ids=changed - unmapped.keys(), before=before)
        for r in rows:
            if r["doc_id"] in unmapped:
                r.pop("passages", None)
                r.update(status="kept", reason=f"{unmapped[r['doc_id']]} passages its stored facts cite are not in the "
                                               "new cut, so the old passages stay")
    apply(lake, p)
    return rows, p
