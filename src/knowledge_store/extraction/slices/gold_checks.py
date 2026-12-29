"""Audit what gold holds for one ontology version, read back from the stored graphs and records: whether each
graph still conforms to its shapes, uses only terms its ontology declares, and traces every fact to the passages,
the model run and the source version it came from. It also adds up the effort the extractions took.

The extractor checks a result before it writes it. This re-reads what was written, so a later change to a graph,
a shapes file or a passage shows up. It writes nothing. `knowledge-store check` reports it (docs/design/layers.md).
"""

from __future__ import annotations

import json
from collections import defaultdict

from rdflib import RDF, Dataset, Graph

from knowledge_store.extraction.domain.validate import shacl_errors
from knowledge_store.extraction.slices.extract import held_at
from knowledge_store.extraction.slices.gold_status import gold_states
from knowledge_store.ingestion import load_passages
from knowledge_store.ontology import CORE_SHAPES, CORE_TTL, KL, versions
from knowledge_store.platform_services import Store, layout

MAX_CONFORMANCE = 100   # each one runs the SHACL validator
MAX_GRAPHS = 500
MAX_RECORDS = 2000
MAX_FAILURES = 20
USAGE = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheWriteInputTokens")


def _result(ids: list[str], limit: int, failures: list[dict]) -> dict:
    return {"checked": min(len(ids), limit), "of": len(ids), "failed": len({f["doc_id"] for f in failures}),
            "failures": failures[:MAX_FAILURES]}


def _graph(lake: Store, version: str, doc_id: str) -> Dataset:
    ds = Dataset(default_union=True)
    ds.parse(data=layout.without_links(lake.get(layout.graph_key(version, doc_id))).decode(), format="nquads")
    return ds


def audit_conformance(lake: Store, version: str, doc_ids) -> dict:
    """Validate each document's stored graph at every version of the chain that holds one, against the core
    provenance shapes and that version's own shapes."""
    ids = sorted(doc_ids)
    chain = versions.chain(lake, version)
    failures, cache = [], {}
    for doc_id in ids[:MAX_CONFORMANCE]:
        for v in held_at(lake, chain, doc_id):
            if v not in cache:
                try:
                    spec, own = versions.load_version(lake, v)
                except Exception as exc:  # noqa: BLE001  (rdflib raises several parse errors; the shapes check names the cause)
                    cache[v] = f"the version's ontology or shapes could not be read: {str(exc)[:200]}"
                else:
                    shapes = Graph().parse(str(CORE_SHAPES), format="turtle")
                    if own is not None:
                        shapes += own
                    tbox = Graph().parse(str(CORE_TTL), format="turtle")
                    if spec.graph is not None:
                        tbox += spec.graph
                    cache[v] = (shapes, tbox)
            if isinstance(cache[v], str):
                failures.append({"doc_id": doc_id, "version": v, "message": cache[v]})
                continue
            data = Graph()
            for t in _graph(lake, v, doc_id).triples((None, None, None)):
                data.add(t)
            ok, messages, _ = shacl_errors(data, *cache[v])
            if not ok:
                failures.append({"doc_id": doc_id, "version": v, "message": "; ".join(messages[:3])[:400]})
    return _result(ids, MAX_CONFORMANCE, failures)


def audit_vocabulary(lake: Store, version: str, doc_ids) -> dict:
    """The relationships and attributes the documents' facts use, against the ones the version's ontology declares."""
    spec, _ = versions.load_version(lake, version)
    allowed = {t.iri for t in (*spec.relations.values(), *spec.attributes.values())}
    ids = sorted(doc_ids)
    failures = []
    for doc_id in ids[:MAX_GRAPHS]:
        for v in held_at(lake, versions.chain(lake, version), doc_id):
            outside = sorted({str(p) for p in _graph(lake, v, doc_id).objects(None, RDF.predicate)} - allowed)
            if outside:
                failures.append({"doc_id": doc_id, "version": v, "message": f"not in ontology {version}: {', '.join(outside)}"[:400]})
    return _result(ids, MAX_GRAPHS, failures)


def _fact_problems(g, a, doc, held: set[str], v: str) -> tuple[list[str], bool]:
    """What is wrong with one fact's provenance, and whether it cites a passage silver no longer holds."""
    problems = []
    runs = list(g.objects(a, KL.extractedBy))
    if not runs or not all(g.value(r, KL.modelId) and g.value(r, KL.ontologyVersion) for r in runs):
        problems.append(f"{v}: a fact does not name the run that extracted it")
    cited = list(g.objects(a, KL.extractedFrom))
    if not cited:
        problems.append(f"{v}: a fact cites no passage")
    own = [p for p in cited if (p, KL.partOf, doc) in g]
    if len(own) < len(cited):
        problems.append(f"{v}: a cited passage is not part of the document")
    return problems, any(str(g.value(p, KL.contentHash) or "") not in held for p in own)


def _graph_problems(lake: Store, v: str, doc_id: str, held: set[str]) -> list[str]:
    g = _graph(lake, v, doc_id)
    doc = next(g.subjects(RDF.type, KL.Document), None)
    problems = []
    if doc is None or str(g.value(doc, KL.contentHash) or "") != doc_id:
        problems.append(f"{v}: the document does not carry its content hash")
    if doc is not None and not g.value(doc, KL.scope):
        problems.append(f"{v}: the document carries no scope")
    stale = 0
    for a in g.subjects(RDF.type, KL.Assertion):
        found, cites_stale = _fact_problems(g, a, doc, held, v)
        problems += found
        stale += cites_stale
    if stale:
        problems.append(f"{v}: {stale} facts cite passages silver does not hold (run remap-citations)")
    return problems


def audit_provenance(lake: Store, version: str, doc_ids, bronze: set[str]) -> dict:
    """Each fact names the model run that made it and the passages it came from, each passage belongs to the document
    and is one silver still holds, and the document is the content of a bronze object (its id is its source version)."""
    ids = sorted(doc_ids)
    failures = []
    for doc_id in ids[:MAX_GRAPHS]:
        problems = [] if doc_id in bronze else ["no bronze object holds this content"]
        held = {p.content_hash for p in load_passages(lake, doc_id)} if lake.exists(layout.passages_key(doc_id)) else set()
        for v in held_at(lake, versions.chain(lake, version), doc_id):
            problems += _graph_problems(lake, v, doc_id, held)
        if problems:
            failures.append({"doc_id": doc_id, "message": "; ".join(dict.fromkeys(problems))[:400]})
    return _result(ids, MAX_GRAPHS, failures)


def extraction_effort(lake: Store, version: str) -> dict:
    """What the extractions at the version took: documents, model tokens by model, and the repair rounds and dropped
    items the constraints cost. A rejected document keeps no usage, so its tokens are not here."""
    states = gold_states(lake, version)
    counts = {"documents": 0, "extracted": 0, "rejected": 0, "not_selected": 0, "repairs": 0, "dropped": 0}
    models: dict[str, dict] = defaultdict(lambda: dict.fromkeys(USAGE, 0))
    read = 0
    for doc_id in sorted(states):
        if read >= MAX_RECORDS:
            break
        key = layout.extraction_key(version, doc_id)
        if not lake.exists(key):
            continue
        read += 1
        rec = json.loads(lake.get(key))
        counts["documents"] += 1
        counts[rec.get("status") if rec.get("status") in ("extracted", "rejected", "not_selected") else "not_selected"] += 1
        counts["repairs"] += rec.get("repairs") or 0
        counts["dropped"] += len(rec.get("dropped") or [])
        usage = rec.get("usage") or {}
        model = (rec.get("run") or {}).get("model_id") or "unknown"
        for k in USAGE:
            models[model][k] += usage.get(k) or 0
    return {**counts, "models": dict(models), "truncated": len(states) > MAX_RECORDS}
