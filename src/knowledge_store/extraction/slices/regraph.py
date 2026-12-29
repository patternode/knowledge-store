"""Regraph: give the entities in the stored gold graphs the IRIs the collection's naming rule makes now.

Entity identity (extraction/domain/naming.py) is part of a graph: when the rule or the equivalences change, the stored
graphs still carry the old IRIs. Each entity IRI is derived again from the entity's own label and root class, as extraction derives it, and every
other triple is kept as it is, so provenance survives even where a document's passages were chunked again since
(a graph rebuilt from the stored extraction result would lose those citations). An assertion's IRI hashes its
subject and object, so it is derived again when either moved.

plan() reads and computes and writes nothing; apply() writes the graphs plan() found different. A document is
skipped, and reported, when an entity in it holds labels that would now be different entities, or has none.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from urllib.parse import unquote

from rdflib import RDF, RDFS, Dataset, Graph, URIRef

from knowledge_store.extraction.domain.naming import Naming
from knowledge_store.extraction.domain.rdf import Iris, to_nquads
from knowledge_store.extraction.slices.extract import held_at
from knowledge_store.extraction.slices.options import options_of
from knowledge_store.ontology import KL
from knowledge_store.ontology import versions
from knowledge_store.platform_services import Store, layout

log = logging.getLogger("regraph")


@dataclass
class Plan:
    version: str
    graphs: int = 0
    unchanged: int = 0
    changed: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    writes: dict[str, bytes] = field(default_factory=dict)
    labels: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    _old_to_new: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    _new_to_old: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))

    def report(self) -> dict:
        merged = [{"iri": n, "was": sorted(o), "labels": sorted(self.labels[n])}
                  for n, o in self._new_to_old.items() if len(o) > 1]
        split = [{"was": o, "now": sorted(n), "labels": sorted(self.labels[o])}
                 for o, n in self._old_to_new.items() if len(n) > 1]
        return {"version": self.version, "graphs": self.graphs, "unchanged": self.unchanged,
                "changed": len(self.changed), "skipped": self.skipped,
                "entities_before": len(self._old_to_new), "entities_after": len(self._new_to_old),
                "merged": sorted(merged, key=lambda m: -len(m["was"])), "split": split}


def _parse(data: bytes, ds: Dataset | None = None) -> Dataset:
    ds = ds if ds is not None else Dataset(default_union=True)
    ds.parse(data=data.decode(), format="nquads")
    return ds


def _mapping(held: dict[str, bytes], own: Dataset, ids: Iris) -> tuple[dict[str, str] | None, str | None]:
    """Old entity IRI -> new, for the entities in own (the graph being rewritten); labels come from every graph
    the document holds, as a delta graph names entities whose labels sit in a base version's graph."""
    union = Dataset(default_union=True)
    for data in held.values():
        _parse(data, union)
    prefix = ids.base + "entity/"
    out: dict[str, str] = {}
    for t in {t for s, _, o in own.triples((None, None, None)) for t in (s, o)}:
        if not (isinstance(t, URIRef) and str(t).startswith(prefix)):
            continue
        names = {str(n) for n in union.objects(t, RDFS.label)}
        if not names:
            return None, f"no label held for {t}"
        new = {str(ids.entity(unquote(str(t)[len(prefix):].split("/")[0]), n)) for n in names}
        if len(new) > 1:
            return None, f"entity {sorted(names)} would split"
        out[str(t)] = new.pop()
    return out, None


def _rewrite(own: Dataset, mapping: dict[str, str], ids: Iris) -> Graph:
    def m(t):
        return URIRef(mapping[str(t)]) if isinstance(t, URIRef) and str(t) in mapping else t

    moved = {str(a): ids.assertion(m(own.value(a, RDF.subject)), own.value(a, RDF.predicate), m(own.value(a, RDF.object)))
             for a in set(own.subjects(RDF.type, KL.Assertion))
             if any(str(own.value(a, p)) in mapping for p in (RDF.subject, RDF.object))}
    g = Graph()
    for prefix, ns in own.namespaces():
        g.bind(prefix, ns)
    for s, p, o in own.triples((None, None, None)):
        g.add(tuple(moved.get(str(t), m(t)) if isinstance(t, URIRef) else t for t in (s, p, o)))
    return g


def plan(lake: Store, version: str | None = None, doc_ids: set[str] | None = None,
         naming: Naming | None = None) -> Plan:
    """naming replaces the collection's own rule, to see what one would do before it is configured."""
    version = version or versions.active_version(lake)
    chain = versions.chain(lake, version)
    naming = naming or options_of(lake).naming
    p = Plan(version=version)
    done: list[tuple] = []
    for i, v in enumerate(chain):
        spec, _ = versions.load_version(lake, v)
        ids = Iris(spec, naming)
        prefix = layout.gold_prefix(v) + "/graph/"
        for key in sorted(k for k in lake.list(prefix) if k.endswith(".nq")):
            doc_id = key[len(prefix):-3]
            if doc_ids is not None and doc_id not in doc_ids:
                continue
            p.graphs += 1
            held = {u: layout.without_links(lake.get(layout.graph_key(u, doc_id)))  # links are written again by the link step
                    for u in [v, *held_at(lake, chain[i + 1:], doc_id)]}
            own = _parse(held[v])
            mapping, why = _mapping(held, own, ids)
            if why:
                p.skipped.append({"version": v, "doc_id": doc_id, "reason": why})
                continue
            names = {old: {str(n) for n in own.objects(URIRef(old), RDFS.label)} for old in mapping}
            moved = any(o != n for o, n in mapping.items())
            data = to_nquads(_rewrite(own, mapping, ids), ids.graph(v, doc_id)) if moved else None
            done.append((v, doc_id, key, mapping, names, data))
    # a delta graph names entities held in its base versions, so a document is moved in every version or in none
    held_back = {s["doc_id"] for s in p.skipped}
    for v, doc_id, key, mapping, names, data in done:
        if doc_id in held_back:
            continue
        for old, new in mapping.items():
            p._old_to_new[old].add(new)
            p._new_to_old[new].add(old)
            p.labels[old] |= names[old]
            p.labels[new] |= names[old]
        if data is None:
            p.unchanged += 1
        else:
            p.changed.append({"version": v, "doc_id": doc_id})
            p.writes[key] = data
    return p


def apply(lake: Store, p: Plan) -> int:
    for key, data in p.writes.items():
        lake.put(key, data, "application/n-quads")
    return len(p.writes)
