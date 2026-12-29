"""Link: tie each entity to the passages whose text names it, with no model call.

A fact links an entity to the passage that states it. Where a passage states no fact the model extracted, no entity
points at it and nothing in the graph leads to it. This step reads every passage of every document in the version's
gold, finds the entity names it contains (whole words, kernel/mentions.py) and writes ks:namedIn links for the passages the entity does not already cite.

The links are not facts. They are written as a second named graph inside the document's own gold file, its graph's IRI
plus /links, so each one can be told apart and a rerun replaces only them: the lines of the file extraction wrote are
kept byte for byte (layout.without_links). They depend on every entity of the version and not on one document, so
they are written again whenever the set of entities may have changed: after an extraction, and on request.

plan() reads and computes and writes nothing; apply() writes the files plan() found different. A document with no
passages file is skipped and reported.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from urllib.parse import unquote

from rdflib import RDF, RDFS, XSD, Dataset, Literal, URIRef
from rdflib.namespace import SKOS

from knowledge_store.extraction.domain.links import plan_links
from knowledge_store.extraction.domain.rdf import Iris
from knowledge_store.extraction.slices.extract import held_at
from knowledge_store.ingestion import load_passages
from knowledge_store.ontology import KL, versions
from knowledge_store.platform_services import Store, layout, withdrawals

log = logging.getLogger("link")

MAX_PASSAGES = 250  # an entity named in more passages than this is too common to say anything
PER_ENTITY = 12     # the links kept for each entity (and as many to public passages)


@dataclass
class Plan:
    version: str
    graphs: int = 0
    documents: int = 0
    passages: int = 0
    uncited: int = 0  # passages no fact cites
    result: dict = field(default_factory=dict)
    writes: dict[str, bytes] = field(default_factory=dict)
    skipped: list[dict] = field(default_factory=list)

    def report(self) -> dict:
        links = self.result.get("links") or {}
        return {"version": self.version, "graphs": self.graphs, "documents": self.documents,
                "passages": self.passages, "passages_no_fact_cites": self.uncited,
                "entities_linked": len(links), "links": sum(len(v) for v in links.values()),
                "entities_too_common": self.result.get("generic", 0),
                "passages_linked": self.result.get("passages", 0),
                "passages_no_fact_cites_now_linked": self.result.get("uncited", 0),
                "files_changed": len(self.writes), "skipped": self.skipped}


def _parse(data: bytes) -> Dataset:
    ds = Dataset(default_union=True)
    ds.parse(data=data.decode(), format="nquads")
    return ds


def _block(ids: Iris, version: str, doc_id: str, pairs: list[tuple[str, str]], info: dict) -> bytes:
    """The links graph of one document, as sorted N-Quads lines so a rerun writes the same bytes."""
    ds = Dataset()
    g = ds.graph(URIRef(str(ids.graph(version, doc_id)) + layout.LINKS_GRAPH))
    d = ids.doc(doc_id)
    for eid, pid in pairs:
        node = ids.passage(pid)
        seq, content_hash = info[pid]
        g.add((URIRef(eid), KL.namedIn, node))
        g.add((node, RDF.type, KL.Passage))
        g.add((node, KL.partOf, d))
        g.add((node, KL.seq, Literal(seq, datatype=XSD.integer)))
        g.add((node, KL.contentHash, Literal(content_hash)))
    lines = sorted(ln for ln in ds.serialize(format="nquads", encoding="utf-8").decode().splitlines() if ln.strip())
    return ("\n".join(lines) + "\n").encode()


def plan(lake: Store, version: str | None = None, doc_ids: set[str] | None = None, *,
         max_passages: int = MAX_PASSAGES, per_entity: int = PER_ENTITY) -> Plan:
    """doc_ids limits the files written; the entities and passages of every document still decide the links."""
    version = version or versions.active_version(lake)
    chain = versions.chain(lake, version)
    spec, _ = versions.load_version(lake, version)
    ids = Iris(spec)
    entity_prefix, passage_prefix = ids.base + "entity/", ids.base + "passage/"
    gone = withdrawals.ids(lake)
    out = Plan(version=version)

    labels: dict[str, set[str]] = defaultdict(set)
    public_labels: dict[str, set[str]] = defaultdict(set)
    degree: Counter = Counter()
    cited: dict[str, set[str]] = defaultdict(set)
    cited_anywhere: set[str] = set()
    scope: dict[str, str] = {}
    files: dict[str, dict[str, bytes]] = {}

    def pid_of(iri) -> str:
        return unquote(str(iri)[len(passage_prefix):])

    def is_entity(t) -> bool:
        return isinstance(t, URIRef) and str(t).startswith(entity_prefix)

    for v in chain:
        prefix = layout.gold_prefix(v) + "/graph/"
        for key in sorted(k for k in lake.list(prefix) if k.endswith(".nq")):
            doc_id = layout.doc_id_from_key(key)
            if doc_id in gone:
                continue
            data = lake.get(key)
            files.setdefault(doc_id, {})[v] = data
            ds = _parse(layout.without_links(data))
            out.graphs += 1
            scope.setdefault(doc_id, str(ds.value(ids.doc(doc_id), KL.scope) or "private"))
            public = scope[doc_id] == "public"
            for s in {s for s in ds.subjects(RDFS.label, None) if is_entity(s)}:
                names = {str(o) for p in (RDFS.label, SKOS.altLabel) for o in ds.objects(s, p)}
                labels[str(s)] |= names
                if public:
                    public_labels[str(s)] |= names
            for a in set(ds.subjects(RDF.type, KL.Assertion)):
                ends = [t for t in (ds.value(a, RDF.subject), ds.value(a, RDF.object)) if is_entity(t)]
                for t in ends:
                    degree[str(t)] += 1
                for p in ds.objects(a, KL.extractedFrom):
                    cited_anywhere.add(pid_of(p))
                    for t in ends:
                        cited[str(t)].add(pid_of(p))
            for s, o in ds.subject_objects(KL.mentionedIn):
                cited[str(s)].add(pid_of(o))
                cited_anywhere.add(pid_of(o))

    scanned, info = [], {}
    for doc_id in sorted(files):
        if not lake.exists(layout.passages_key(doc_id)):
            out.skipped.append({"doc_id": doc_id, "reason": "no passages file"})
            continue
        for p in load_passages(lake, doc_id):
            scanned.append({"id": p.passage_id, "doc": doc_id, "seq": p.seq, "scope": scope[doc_id], "text": p.text})
            info[p.passage_id] = (p.seq, p.content_hash)
    out.documents = len(files)
    out.passages = len(scanned)
    out.uncited = sum(1 for p in scanned if p["id"] not in cited_anywhere)

    entities = [{"id": e, "links": degree[e], "cited": cited[e],
                 "names": [(n, n in public_labels[e]) for n in sorted(names)]} for e, names in labels.items()]
    out.result = plan_links(entities, scanned, cited_anywhere, max_passages=max_passages, per_entity=per_entity)

    pairs: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for eid, items in out.result["links"].items():
        for item in items:
            pairs[item["doc"]].append((eid, item["id"]))
    for doc_id, held_files in files.items():
        if doc_ids is not None and doc_id not in doc_ids:
            continue
        held = [v for v in held_at(lake, chain, doc_id) if v in held_files]  # newest first
        for i, v in enumerate(held):
            data = layout.without_links(held_files[v])
            if i == 0 and pairs.get(doc_id):
                if not data.endswith(b"\n"):
                    data += b"\n"
                data += _block(ids, v, doc_id, sorted(pairs[doc_id]), info)
            if data != held_files[v]:
                out.writes[layout.graph_key(v, doc_id)] = data
    return out


def apply(lake: Store, p: Plan) -> int:
    for key, data in p.writes.items():
        lake.put(key, data, "application/n-quads")
    return len(p.writes)
