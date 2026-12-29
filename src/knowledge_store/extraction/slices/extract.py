"""Extract: silver -> gold, against the active ontology version.

Which work a document needs depends on the active version's kind and on what gold already holds:

    no gold anywhere in the version's chain  -> full extraction at the active version
    held at a base version, active additive  -> delta extraction of the added terms, if selected
    held at a base version, active descriptive -> nothing (labels changed, facts did not)

A document is done at a version when gold/<version>/extractions/<doc>.json exists, whatever
its status (extracted, rejected, not_selected), so a sweep never pays for the same document
twice. --retry-rejected and a rerun of chosen documents redo those deliberately. A document the model
could not be asked about (no sign-in, no access, no connection, over the limit) is not judged: it gets no
record, no further document starts, and the next sweep takes it.

Delta selection is a heuristic, and the README says so: a document is selected when its
candidates name a new term, when its passages contain a new term's label or synonym, or when
it holds entities of a class that gained a subclass (they may need retyping). A new term can
apply to a document none of these catch; --all-delta runs the delta over every document.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import uuid
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor, as_completed

from rdflib import RDF, RDFS, Dataset

from knowledge_store.kernel.parallel import fan_out
from knowledge_store.platform_services import layout
from knowledge_store.platform_services import ledger
from knowledge_store.platform_services import model_faults
from knowledge_store.platform_services import Profile
from knowledge_store.extraction.slices.extractor import ExtractionOutcome, Extractor, run_record
from knowledge_store.extraction.domain.rdf import Iris, data_base, to_nquads
from knowledge_store.extraction.domain.shortlist import EntityIndex
from knowledge_store.extraction.slices.options import options_of
from knowledge_store.ontology import model
from knowledge_store.ontology import versions
from knowledge_store.ontology import KL
from knowledge_store.platform_services import Store, put_json
from knowledge_store.ingestion import load_doc, load_passages, silver_doc_ids

log = logging.getLogger("extract")

MAX_HINTS = 15   # synonyms shown to the model for one document

UNREACHABLE = ("credentials", "setup", "denied", "throttled", "network")   # a timeout may be the document's own doing


class ModelUnavailable(RuntimeError):
    """The model could not be asked, for a reason that is not the document. Its text is the fixed reason."""

    def __init__(self, kind: str):
        super().__init__(model_faults.REASONS[kind])
        self.kind = kind


def _entity_index(lake: Store, version: str, spec: model.OntologySpec, public: bool) -> EntityIndex:
    """The entities the last projection holds, by the names a document may be offered: for a public document, only
    what public documents say, since its own graph then states the name and type it reuses."""
    key = layout.index_key(version, "entities")
    rows = []
    for e in json.loads(lake.get(key)) if lake.exists(key) else []:
        seen = e.get("public") if public else e
        if seen and seen["type"] in spec.classes:
            rows.append({"id": e["id"], "type": seen["type"], "name": e["label"],
                         "names": [e["label"], *(seen.get("aliases") or [])], "docs": len(e.get("docs") or ())})
    return EntityIndex(rows)


def _done(lake: Store, version: str, doc_id: str) -> dict | None:
    key = layout.extraction_key(version, doc_id)
    return json.loads(lake.get(key)) if lake.exists(key) else None


def _usage(prior: dict | None) -> dict:
    """The tokens a full extraction used. A delta read only the new terms, so it says little about a whole one."""
    if not prior or prior.get("status") != "extracted" or prior.get("delta"):
        return {}
    u = prior.get("usage") or {}
    return {k: u.get(k) or 0 for k in ("inputTokens", "outputTokens")} if u else {}


def own_usage(lake: Store, chain: list[str], doc_id: str) -> dict:
    """The tokens this document's own last full extraction used, or {} when it has had none."""
    return next((u for v in chain if (u := _usage(_done(lake, v, doc_id)))), {})


def average_usage(lake: Store, version: str, doc_ids: list[str]) -> dict:
    """The mean tokens of the full extractions at the version."""
    found = [u for u in fan_out(lambda d: _usage(_done(lake, version, d)), doc_ids) if u]
    return {k: round(sum(u[k] for u in found) / len(found)) for k in found[0]} if found else {}


def held_at(lake: Store, chain: list[str], doc_id: str) -> list[str]:
    """The versions in chain at which gold holds a graph for the document."""
    return [v for v in chain if lake.exists(layout.graph_key(v, doc_id))]


def known_entities(lake: Store, spec: model.OntologySpec, versions_held: list[str], doc_id: str) -> dict[str, dict]:
    """ref -> {iri, type, name} for the entities already held for a document."""
    ds = Dataset(default_union=True)
    for v in versions_held:
        ds.parse(data=lake.get(layout.graph_key(v, doc_id)).decode(), format="nquads")
    ents: dict[str, dict] = {}
    for s in sorted(set(ds.subjects(KL.mentionedIn, None, unique=True)), key=str):
        types = [model.local_name(t) for t in ds.objects(s, RDF.type) if str(t).startswith(spec.namespace)]
        types = [t for t in types if t in spec.classes]
        name = ds.value(s, RDFS.label)
        if types and name:
            # the most specific type: one that is not an ancestor of another
            best = next((t for t in types if not any(t != u and spec.is_a(u, t) for u in types)), types[0])
            ents[str(s)] = {"iri": str(s), "type": best, "name": str(name)}
    return {f"k{i + 1}": v for i, v in enumerate(ents.values())}


def select_for_delta(lake: Store, spec: model.OntologySpec, delta_terms: list[str], chain: list[str],
                     doc_id: str, held: list[str]) -> str | None:
    """Why a document is selected for a delta run, or None."""
    names = {model.normalise(n) for t in delta_terms if spec.term(t) for n in spec.term(t).names()}
    for v in held:
        key = layout.candidates_key(v, doc_id)
        if lake.exists(key):
            for line in lake.get(key).decode().splitlines():
                if line.strip() and model.normalise(json.loads(line)["term"]) in names:
                    return "candidate"
    text = " ".join(p.text.lower() for p in load_passages(lake, doc_id))
    norm_text = " " + model.normalise(text) + " "
    if any(f" {n} " in norm_text for n in names if n):
        return "lexical"
    parents = {p for t in delta_terms if t in spec.classes for p in spec.classes[t].parents}
    if parents:
        known = known_entities(lake, spec, held, doc_id)
        if any(spec.is_a(k["type"], p) for k in known.values() for p in parents):
            return "retype"
    return None


def extract_one(lake: Store, extractor: Extractor, version: str, doc_id: str, run: dict,
                known: dict[str, dict] | None = None, hints: list[str] | None = None) -> dict:
    doc = load_doc(lake, doc_id)
    passages = load_passages(lake, doc_id)
    ids = Iris(extractor.spec, extractor.naming)
    with ledger.subject(doc_id[:16]):
        try:
            out: ExtractionOutcome = extractor.extract(doc, passages, run, known=known, hints=hints)
        except Exception as e:
            kind = model_faults.kind(e)
            if kind in UNREACHABLE:
                raise ModelUnavailable(kind) from e
            row = {"doc_id": doc_id, "status": "rejected", "error": repr(e)[:1000], "run_id": run["run_id"]}
            put_json(lake, layout.rejected_key(version, doc_id), row)
            if not lake.exists(layout.graph_key(version, doc_id)):   # a redo that fails leaves the facts it had
                put_json(lake, layout.extraction_key(version, doc_id), row)
            return row
    lake.put(layout.graph_key(version, doc_id), to_nquads(out.graph, ids.graph(version, doc_id)), "application/n-quads")
    if out.candidates:
        lake.put(layout.candidates_key(version, doc_id),
                 "\n".join(json.dumps(c) for c in out.candidates).encode(), "application/x-ndjson")
    else:
        lake.delete(layout.candidates_key(version, doc_id))
    lake.delete(layout.rejected_key(version, doc_id))   # an earlier attempt's
    counts = {k: len(out.result.get(k) or []) for k in ("entities", "attributes", "relations")}
    row = {"doc_id": doc_id, "status": "extracted", "run": run, "repairs": out.repairs, "dropped": out.dropped,
           "usage": out.usage, "counts": counts, "candidates": len(out.candidates), "delta": bool(run.get("delta")),
           "result": out.result, "at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds")}
    if known and not run.get("delta"):   # what the refs in result mean
        row["reused"] = known
    put_json(lake, layout.extraction_key(version, doc_id), row)
    return {k: v for k, v in row.items() if k != "result"}


def extract_all(lake: Store, client, model_id: str, profile: Profile, *, workers: int = 4,
                limit: int | None = None, retry_rejected: bool = False, all_delta: bool = False,
                run_id: str | None = None, doc_ids: Collection[str] | None = None, redo: bool = False,
                should_stop=None) -> list[dict]:
    """Extract each silver document with no record at the active version. doc_ids limits the run to those
    documents, and redo extracts each of them again in full whatever its record says. should_stop, once
    true, keeps documents not yet started from starting."""
    if redo and doc_ids is None:
        raise ValueError("a redo names its documents")
    version = versions.active_version(lake)
    if not version:
        log.info("no active ontology: nothing to extract (run discovery, curate and publish a version)")
        return []
    spec, shapes = versions.load_version(lake, version)
    m = versions.manifest(lake, version)
    chain = versions.chain(lake, version)
    bases = chain[1:]
    run_id = run_id or dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%S-") + uuid.uuid4().hex[:6]
    ledger.set_run("extract", run_id)
    opts = options_of(lake)
    how = {"shapes": shapes, "naming": opts.naming, "guidance": opts.guidance}
    full = Extractor(client, model_id, spec, profile, **how)
    delta = (Extractor(client, model_id, spec, profile, **how, only=set(m["delta_terms"]))
             if m["kind"] == "additive" and m["delta_terms"] else None)
    from knowledge_store.extraction.slices.bind_tables import mapped_doc_ids
    mapped = mapped_doc_ids(lake)

    indexes: dict[bool, EntityIndex] = {}

    def offered(doc_id: str) -> dict[str, dict] | None:
        """The entities other documents hold that this one names, for it to reuse."""
        public = load_doc(lake, doc_id).get("scope", "public") == "public"
        if public not in indexes:
            indexes[public] = _entity_index(lake, version, spec, public)
        text = " ".join(p.text for p in load_passages(lake, doc_id))
        return {f"k{i + 1}": {"iri": data_base(spec) + e["id"], "type": e["type"], "name": e["name"], "mention": True}
                for i, e in enumerate(indexes[public].pick(text, opts.reuse_entities))} or None

    def add_full(doc_id: str, **more) -> None:
        known = offered(doc_id) if opts.reuse_entities else None
        todo.append((doc_id, known, {**run_record(run_id, model_id, version), **opts.stamp(), **more,
                                     **({"offered": len(known or {})} if opts.reuse_entities else {})}))

    todo: list[tuple[str, dict | None, dict]] = []
    rows: list[dict] = []
    for doc_id in silver_doc_ids(lake):
        if doc_id in mapped or (doc_ids is not None and doc_id not in doc_ids):
            continue
        if redo:
            add_full(doc_id, selected="redo")
            continue
        prior = _done(lake, version, doc_id)
        if prior and not (retry_rejected and prior["status"] == "rejected"):
            continue
        held = held_at(lake, bases, doc_id)
        if not held:
            add_full(doc_id)
        elif delta is None:
            row = {"doc_id": doc_id, "status": "not_selected", "reason": f"{m['kind']} version: no new terms"}
            put_json(lake, layout.extraction_key(version, doc_id), row)
            rows.append(row)
        else:
            why = "all" if all_delta else select_for_delta(lake, spec, m["delta_terms"], chain, doc_id, held)
            if why:
                known = known_entities(lake, spec, held, doc_id)
                todo.append((doc_id, known, {**run_record(run_id, model_id, version, delta=True), **opts.stamp(),
                                            "selected": why}))
            else:
                row = {"doc_id": doc_id, "status": "not_selected", "reason": "no sign of the new terms"}
                put_json(lake, layout.extraction_key(version, doc_id), row)
                rows.append(row)
        if limit is not None and len(todo) >= limit:
            break
    log.info("extract %s at %s (%s): %d documents to extract", run_id, version, m["kind"], len(todo))
    down, unavailable = threading.Event(), None

    def start(doc_id: str, known: dict | None, run: dict) -> dict | None:
        if down.is_set() or (should_stop and should_stop()):
            return None
        try:
            hints = None
            if profile.synonyms:
                text = " ".join(p.text for p in load_passages(lake, doc_id))
                hints = [f"{term} = {name}" for term, name in profile.synonyms.found(text)[:MAX_HINTS]]
            return extract_one(lake, delta if run["delta"] else full, version, doc_id, run, known, hints)
        except ModelUnavailable:
            down.set()
            raise

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = [pool.submit(start, *t) for t in todo]
        for f in as_completed(futs):
            try:
                row = f.result()
            except ModelUnavailable as e:
                unavailable = unavailable or e
                continue
            if row is not None:
                rows.append(row)
                log.info("%s %s", row["doc_id"][:12], row["status"])
    if unavailable:   # raised once those in progress have finished and written what they found
        raise unavailable
    return rows
