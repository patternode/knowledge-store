"""The pipeline sweep: ingest -> refine -> (discover) -> extract -> candidates -> project -> load.

One entry point for every trigger: an upload (S3 event -> EventBridge -> SQS -> Pipe -> ECS
task), the schedule (EventBridge Scheduler, the safety net for missed events) and a person
running it by hand. Every step is idempotent, so the sweep is also the recovery path: rerun it
and it does exactly the work that is missing.

The sweep runs over every collection (collections.py) in turn; one failing collection is
recorded in its status and does not stop the others. Only one sweep runs at a time: the lock is an S3 object created with a conditional write, so
two tasks started by one burst of uploads cannot both win. The loser exits at once, and the
winner keeps sweeping until a round finds nothing new, so uploads that arrive mid-run are
picked up by the run already going. A lock older than LOCK_TTL is taken over (a task that died).

Ontology mode (config/settings.json, from tfvars):

    curated  (default) with no active ontology, discovery writes a draft and extraction waits
             until a person curates and publishes a version.
    auto     with no active ontology, discovery's draft is published as 0.1.0 and activated,
             so an upload goes all the way to the portal unattended. The version is marked
             provisional; curate it and publish 0.1.1 or 1.0.0 in its place when ready.

A provided ontology (config/ontology/, from the collection's ontology_dir in tfvars) takes the
place of discovery in either mode: the sweep publishes and activates it, and extracts against it
(ontology/slices/provided.py).
"""

from __future__ import annotations

from knowledge_store.extraction import mapped_doc_ids

import datetime as dt
import json
import logging
import os
import socket
import tempfile
import time
from pathlib import Path

from knowledge_store.platform_services.slices import collections
from knowledge_store.platform_services.domain import layout
from knowledge_store.platform_services.slices.config import load_profile, load_sources
from knowledge_store.platform_services.slices.run_records import RunRecorder
from knowledge_store.ontology.slices import candidates
from knowledge_store.ontology.slices import discover
from knowledge_store.ontology.slices import provided
from knowledge_store.ontology.slices import versions
from knowledge_store.platform_services.ports import Store, put_json
from knowledge_store.extraction.slices.bind_tables import bind
from knowledge_store.extraction.slices.extract import extract_all
from knowledge_store.extraction.slices.rescope import rescope_graphs
from knowledge_store.ingestion.adapters.registry import ingest_source
from knowledge_store.knowledge_graph.adapters.loading import load_documents, load_graph, load_sparql, sync_passages
from knowledge_store.knowledge_graph.slices.embed import rescope_vectors
from knowledge_store.knowledge_graph.slices.project import project
from knowledge_store.ingestion.slices.refine import refine_all, silver_doc_ids

log = logging.getLogger("run")

LOCK_TTL_S = 6 * 3600
MAX_ROUNDS = 5

DEFAULT_SETTINGS = {"ontology_mode": "curated", "discovery_min_docs": 5, "discovery_sample": 20,
                    "discovery_resamples": 2, "discovery_target_classes": 15, "discovery_review": True,
                    "extraction_workers": 4}


def settings(lake: Store) -> dict:
    s = dict(DEFAULT_SETTINGS)
    if lake.exists(layout.CONFIG_SETTINGS):
        s.update(json.loads(lake.get(layout.CONFIG_SETTINGS)))
    return s


def acquire(lake: Store, owner: str) -> bool:
    body = json.dumps({"owner": owner, "at": time.time()}).encode()
    if lake.put_if_absent(layout.PIPELINE_LOCK, body):
        return True
    try:
        held = json.loads(lake.get(layout.PIPELINE_LOCK))
    except Exception:
        return False
    if time.time() - float(held.get("at", 0)) > LOCK_TTL_S:
        log.warning("taking over a stale lock held by %s", held.get("owner"))
        lake.delete(layout.PIPELINE_LOCK)
        return lake.put_if_absent(layout.PIPELINE_LOCK, body)
    return False


def release(lake: Store) -> None:
    lake.delete(layout.PIPELINE_LOCK)


def drafts(lake: Store) -> list[dict]:
    out = []
    for key in lake.list(layout.ONTOLOGY_DRAFTS + "/"):
        if key.endswith("/report.json"):
            r = json.loads(lake.get(key))
            out.append({"draft_id": r["draft_id"], "kind": r["kind"], "counts": r.get("counts"),
                        "proposed_version": r.get("proposed_version"), "diff": r.get("diff", {}).get("kind")})
    return sorted(out, key=lambda d: d["draft_id"])


def write_status(lake: Store, stage: str, extra: dict | None = None) -> None:
    active = versions.active_version(lake)
    put_json(lake, layout.STATUS, {
        "stage": stage, "active_version": active, "drafts": drafts(lake),
        "silver_documents": len(silver_doc_ids(lake)),
        "updated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"), **(extra or {})})


def _auto_publish(lake: Store, report: dict) -> None:
    pre = f"{layout.ONTOLOGY_DRAFTS}/{report['draft_id']}"
    with tempfile.TemporaryDirectory() as tmp:
        for name in ("ontology.ttl", "shapes.ttl"):
            Path(tmp, name).write_bytes(lake.get(f"{pre}/{name}"))
        versions.publish(lake, tmp, by="pipeline (ontology_mode=auto)", activate=True,
                         note=f"Provisional: published unreviewed from discovery draft {report['draft_id']}.")


def _load(lake: Store, stats: dict) -> None:
    for name, step in (("graph", load_graph), ("documents", load_documents), ("sparql", load_sparql),
                       ("passages", sync_passages)):
        try:
            loaded = step(lake)
            if loaded:
                stats[name] = {"key": loaded["key"], **loaded["counts"]}
        except Exception as e:  # the portal answers from memory until a load succeeds; the next sweep retries
            log.exception("%s load failed", name)
            stats[f"{name}_error"] = repr(e)[:300]


def settle_scopes(lake: Store, stats: dict) -> None:
    """Carry a change of scope from silver to everything served, before extraction: closing off content
    must not wait for a model. layout.RESCOPE goes last, so an interrupted run does this again."""
    if not lake.exists(layout.RESCOPE):
        return
    stats["rescoped"] = {"graphs": rescope_graphs(lake), "vectors": rescope_vectors(lake)}
    version = versions.active_version(lake)
    if version and lake.exists(layout.index_key(version, "summary")):
        bind(lake)
        project(lake)
        _load(lake, stats)
    lake.delete(layout.RESCOPE)


def sweep_once(lake: Store, client_factory, model_id: str, cfg: dict) -> dict:
    """One round. What it did to each item is recorded even when the round fails (run_records.py)."""
    record = RunRecorder(lake)
    try:
        return _sweep(lake, client_factory, model_id, cfg, record)
    finally:
        record.flush()


def _sweep(lake: Store, client_factory, model_id: str, cfg: dict, record: RunRecorder) -> dict:
    stats: dict = {"run_id": record.run_id, "ingest": {}, "refined": 0, "extracted": 0}
    for source in load_sources(lake):
        s, items = ingest_source(lake, source)
        record.add("ingest", items)
        stats["ingest"][source.name] = s.as_dict()
    # A provided ontology, including its mapping, is published before refine. Otherwise a CSV
    # the mapping names is parsed as prose on the sweep that first sees it, and the table is
    # not the source of those bytes.
    provided_now = provided.apply(lake)
    if provided_now:
        stats["ontology"] = provided_now
    refined = refine_all(lake, mapped=mapped_doc_ids(lake))
    record.add("refine", refined)
    stats["refined"] = sum(1 for r in refined if r["status"] == "refined")
    settle_scopes(lake, stats)
    profile = load_profile(lake)
    if not versions.active_version(lake):
        n = len(silver_doc_ids(lake))
        if n < cfg["discovery_min_docs"]:
            write_status(lake, "waiting_for_documents", {"needed": cfg["discovery_min_docs"]})
            return stats
        if not drafts(lake) or cfg["ontology_mode"] == "auto":
            write_status(lake, "discovering")
            report = discover.discover(client_factory(), model_id, lake, profile,
                                       sample=min(cfg["discovery_sample"], n),
                                       resamples=cfg["discovery_resamples"],
                                       target_classes=cfg["discovery_target_classes"],
                                       review=cfg["discovery_review"])
            stats["discovered"] = report["draft_id"]
            if cfg["ontology_mode"] == "auto":
                _auto_publish(lake, report)
        if not versions.active_version(lake):
            write_status(lake, "awaiting_curation")
            return stats
    write_status(lake, "extracting")
    rows = extract_all(lake, client_factory(), model_id, profile, workers=cfg["extraction_workers"])
    stats["extracted"] = sum(1 for r in rows if r["status"] == "extracted")
    stats["rejected"] = sum(1 for r in rows if r["status"] == "rejected")
    record.add("extract", rows, version=versions.active_version(lake))
    stats["bind"] = bind(lake)
    if rows or stats["bind"].get("written") or not lake.exists(layout.index_key(versions.active_version(lake), "summary")):
        candidates.build_register(lake, versions.active_version(lake))
        stats["projection"] = project(lake)
    _load(lake, stats)
    write_status(lake, "ready", {"last_run": stats})
    return stats


def run_collection(lake: Store, client_factory, model_id: str) -> list[dict]:
    cfg = settings(lake)
    rounds = []
    try:
        for _ in range(MAX_ROUNDS):
            stats = sweep_once(lake, client_factory, model_id, cfg)
            rounds.append(stats)
            log.info("round: %s", json.dumps(stats, default=str))
            new = sum(s.get("stored", 0) for s in stats["ingest"].values())
            if not new and not stats.get("discovered"):
                break
    except Exception as e:
        log.exception("sweep failed")
        write_status(lake, "failed", {"error": repr(e)[:1000]})
        rounds.append({"failed": repr(e)[:300]})
    return rounds


def run(root: Store, client_factory, model_id: str, only: list[str] | None = None) -> dict[str, list[dict]]:
    """Sweep every collection (or only those named) under one lock on the whole lake."""
    owner = f"{socket.gethostname()}-{os.getpid()}"
    if not acquire(root, owner):
        log.info("another sweep holds the lock: nothing to do")
        return {}
    try:
        out = {}
        for cid in collections.ids(root):
            if only and cid not in only:
                continue
            log.info("collection %s", cid)
            out[cid] = run_collection(collections.scoped(root, cid), client_factory, model_id)
        return out
    finally:
        release(root)
