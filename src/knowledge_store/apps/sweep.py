"""The pipeline sweep: ingest -> refine -> (discover) -> extract -> candidates -> project -> load.

One entry point for every trigger: an upload (S3 event -> EventBridge -> SQS -> Pipe -> ECS
task), the schedule (EventBridge Scheduler, the safety net for missed events) and a person
running it by hand. Every step is idempotent, so the sweep is also the recovery path: rerun it
and it does exactly the work that is missing.

The sweep runs over every collection (collections.py) in turn; one failing collection is
recorded in its status and does not stop the others. Each collection has its own lock, so runs on
different collections go side by side and one runs on a collection at a time: the lock is an S3 object
created with a conditional write, so two tasks started by one burst of uploads cannot both win. The
loser skips that collection, and the winner keeps sweeping it until a round finds nothing new, so
uploads that arrive mid-run are picked up by the run already going. A lock older than LOCK_TTL is
taken over (a task that died). `knowledge-store cancel` asks the run that holds a lock to stop: the
documents it has started finish, nothing new starts, and the next run does the rest.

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
from knowledge_store.platform_services.ports import Store, get_if_present, put_json
from knowledge_store.extraction.slices.bind_tables import bind
from knowledge_store.extraction.slices.extract import ModelUnavailable, extract_all
from knowledge_store.extraction.slices.rescope import rescope_graphs
from knowledge_store.ingestion.adapters.registry import ingest_source
from knowledge_store.knowledge_graph.adapters.loading import load_documents, load_graph, load_sparql, sync_passages
from knowledge_store.knowledge_graph.slices.embed import rescope_vectors
from knowledge_store.knowledge_graph.slices.project import project
from knowledge_store.knowledge_graph.slices.serving_status import served_summary
from knowledge_store.extraction.slices import link_mentions, remap_citations
from knowledge_store.extraction.slices.options import options_of
from knowledge_store.ingestion.slices import snapshot
from knowledge_store.ingestion.slices.refine import refine_all, silver_doc_ids

log = logging.getLogger("run")

LOCK_TTL_S = 6 * 3600
MAX_ROUNDS = 5

DEFAULT_SETTINGS = {"ontology_mode": "curated", "discovery_min_docs": 5, "discovery_sample": 20,
                    "discovery_resamples": 2, "discovery_target_classes": 15, "discovery_review": True,
                    "extraction_workers": 4, "corpus_approval": "off"}


def settings(lake: Store) -> dict:
    s = dict(DEFAULT_SETTINGS)
    if lake.exists(layout.CONFIG_SETTINGS):
        s.update(json.loads(lake.get(layout.CONFIG_SETTINGS)))
    return s


def whole_lake_locked(lake: Store) -> bool:
    """Whether a release from before per-collection locks is sweeping: it takes one lock for the whole lake.
    Until that goes, no run here starts, so an older run and a newer one never work on one collection."""
    whole = getattr(lake, "whole", lake)
    if whole is lake or not whole.exists(layout.PIPELINE_LOCK):
        return False
    try:
        return time.time() - float(json.loads(whole.get(layout.PIPELINE_LOCK)).get("at", 0)) <= LOCK_TTL_S
    except Exception:
        return True


def acquire(lake: Store, owner: str) -> bool:
    if whole_lake_locked(lake):
        return False
    body = json.dumps({"owner": owner, "at": time.time()}).encode()
    if lake.put_if_absent(layout.PIPELINE_LOCK, body):
        lake.delete(layout.PIPELINE_CANCEL)   # a request left for an earlier run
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


def owner_name(pid: int | None = None) -> str:
    """The name a process of this host takes locks under."""
    return f"{socket.gethostname()}-{pid or os.getpid()}"


def holder(lake: Store) -> str | None:
    """Who holds the collection's lock."""
    body = get_if_present(lake, layout.PIPELINE_LOCK)
    return json.loads(body).get("owner") if body is not None else None


def release(lake: Store) -> None:
    lake.delete(layout.PIPELINE_LOCK)
    lake.delete(layout.PIPELINE_CANCEL)


class Cancelled(Exception):
    """A person asked the run to stop, and it has reached a place where it can."""


def request_cancel(lake: Store, by: str = "") -> bool:
    """Ask the run that holds the collection's lock to stop. False when none does."""
    owner = holder(lake)
    if not owner:
        return False
    put_json(lake, layout.PIPELINE_CANCEL, {"owner": owner, "by": by, "at": time.time()})
    return True


class CancelPoll:
    """Whether the run was asked to stop: asked before every document, read from the lake once a second."""

    def __init__(self, lake: Store, owner: str, every: float = 1.0):
        self.lake, self.owner, self.every, self.at, self.hit = lake, owner, every, None, False

    def __call__(self) -> bool:
        if not self.hit and (self.at is None or time.monotonic() - self.at >= self.every):
            self.at = time.monotonic()
            body = get_if_present(self.lake, layout.PIPELINE_CANCEL)
            self.hit = body is not None and json.loads(body).get("owner") == self.owner
        return self.hit


def _never() -> bool:
    return False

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


def _rebuild(lake: Store, version: str, stats: dict, record: RunRecorder) -> dict | None:
    """Everything derived from gold as a whole: the mention links, when the collection has them, the candidate
    register and the projection. Links that cannot be made are recorded, and the projection goes ahead without."""
    if options_of(lake).link_mentions:
        try:
            plan = link_mentions.plan(lake, version)
            link_mentions.apply(lake, plan)
            report = plan.report()
            stats["links"] = {k: report[k] for k in ("links", "entities_linked", "files_changed")}
            record.add("link", [{"status": "linked", "counts": stats["links"]}], version=version)
        except Exception as e:
            log.exception("linking mentions failed")
            stats["links_error"] = repr(e)[:300]
            record.add("link", [{"status": "failed", "error": repr(e)}], version=version)
    candidates.build_register(lake, version)
    return project(lake)


def settle(lake: Store, stats: dict, record: RunRecorder) -> None:
    """Carry a change of scope, a withdrawal or a restore to everything served, before extraction: closing
    off content must not wait for a model. layout.RESCOPE goes last, so an interrupted run does this again."""
    version, moved = versions.active_version(lake), lake.exists(layout.RESCOPE)
    if moved:
        stats["rescoped"] = {"graphs": rescope_graphs(lake), "vectors": rescope_vectors(lake)}
    served = served_summary(lake, version) if version else {"built": False}
    if served["built"] and (moved or served["stale"]):
        bind(lake)
        _rebuild(lake, version, stats, record)
        _load(lake, stats)
    if moved:
        lake.delete(layout.RESCOPE)


def sweep_once(lake: Store, client_factory, model_id: str, cfg: dict, redo: dict | None = None,
               stop=_never) -> dict:
    """One round. What it did to each item is recorded even when the round fails (run_records.py).
    redo is a person's request to run a stage again for chosen documents (rerun.py)."""
    record = RunRecorder(lake)
    try:
        return _sweep(lake, client_factory, model_id, cfg, record, redo or {}, stop)
    finally:
        record.flush()


def _reparse(lake: Store, redo: dict, record: RunRecorder, stop) -> None:
    """Parse the chosen documents again, pointing their stored facts at the new passages in the same step. A
    document whose facts cannot follow keeps its old passages, and redo["documents"] is left naming only those,
    which are parsed and extracted again."""
    given = {"mapped": mapped_doc_ids(lake), "approved": snapshot.gate(lake), "should_stop": stop}
    rows, _ = remap_citations.reparse(lake, redo["documents"], **given)
    record.add("refine", rows)
    redo["documents"] = [r["doc_id"] for r in rows if r["status"] == "kept"]
    if redo["documents"]:
        record.add("refine", refine_all(lake, reparse=True, doc_ids=redo["documents"], **given))


def _sweep(lake: Store, client_factory, model_id: str, cfg: dict, record: RunRecorder, redo: dict, stop) -> dict:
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
    if redo.get("stage") == "reparse":
        _reparse(lake, redo, record, stop)
    refined = refine_all(lake, mapped=mapped_doc_ids(lake), approved=snapshot.gate(lake), should_stop=stop)
    record.add("refine", refined)
    stats["refined"] = sum(1 for r in refined if r["status"] == "refined")
    settle(lake, stats, record)
    if stop():
        raise Cancelled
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
    how, rows = {"workers": cfg["extraction_workers"], "should_stop": stop}, []
    if redo.get("stage") in ("reparse", "extract", "retry_rejected") and redo["documents"]:
        rejected = redo["stage"] == "retry_rejected"
        rows = extract_all(lake, client_factory(), model_id, profile, doc_ids=redo["documents"], redo=not rejected,
                           retry_rejected=rejected, **how)
    rows += extract_all(lake, client_factory(), model_id, profile, **how)
    stats["extracted"] = sum(1 for r in rows if r["status"] == "extracted")
    stats["rejected"] = sum(1 for r in rows if r["status"] == "rejected")
    record.add("extract", rows, version=versions.active_version(lake))
    stats["bind"] = bind(lake)
    if rows or redo or stats["bind"].get("written") or not lake.exists(layout.index_key(versions.active_version(lake), "summary")):
        stats["projection"] = _rebuild(lake, versions.active_version(lake), stats, record)
    _load(lake, stats)
    if stop():
        raise Cancelled   # what it extracted is served; the rest waits for the next run
    write_status(lake, "ready", {"last_run": stats})
    return stats


def run_collection(lake: Store, client_factory, model_id: str, redo: dict | None = None, stop=_never) -> list[dict]:
    cfg = settings(lake)
    rounds = []
    try:
        for _ in range(MAX_ROUNDS):
            stats = sweep_once(lake, client_factory, model_id, cfg, redo, stop)
            redo = None   # later rounds only pick up what arrived meanwhile
            rounds.append(stats)
            log.info("round: %s", json.dumps(stats, default=str))
            new = sum(s.get("stored", 0) for s in stats["ingest"].values())
            if not new and not stats.get("discovered"):
                break
    except Cancelled:
        log.info("the run was cancelled")
        write_status(lake, "cancelled")
        rounds.append({"cancelled": True})
    except ModelUnavailable as e:   # said in its fixed words: the exception's own can name accounts and endpoints
        log.exception("sweep stopped: the model cannot be reached")
        write_status(lake, "failed", {"error": str(e), "model_fault": e.kind})
        rounds.append({"failed": str(e)})
    except Exception as e:
        log.exception("sweep failed")
        write_status(lake, "failed", {"error": repr(e)[:1000]})
        rounds.append({"failed": repr(e)[:300]})
    return rounds


def run(root: Store, client_factory, model_id: str, only: list[str] | None = None,
        redo: dict | None = None) -> dict[str, list[dict]]:
    """Sweep every collection (or only those named), each under its own lock; one another run holds is
    skipped. redo (rerun.py) runs a stage again for chosen documents of the one collection named."""
    if redo and len(only or []) != 1:
        raise ValueError("a rerun is for one collection")
    owner, out = owner_name(), {}
    for cid in collections.ids(root):
        if only and cid not in only:
            continue
        lake = collections.scoped(root, cid)
        if not acquire(lake, owner):
            log.info("another sweep holds the lock of %s: skipped", cid)
            continue
        try:
            log.info("collection %s", cid)
            out[cid] = run_collection(lake, client_factory, model_id, redo, CancelPoll(lake, owner))
        finally:
            release(lake)
    return out
