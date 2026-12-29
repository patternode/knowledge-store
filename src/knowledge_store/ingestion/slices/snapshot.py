"""Approve a snapshot of the corpus before it is prepared (docs/design/layers.md).

The snapshot is an inventory of what the collection holds now: its sources (name, kind and scope) and
every refined document with its scope and source. A document's id is the hash of its bytes, so the ids are
the source versions: the same id is the same content, and a changed file is a new document. A steward's
approval is a record in the lake (corpus/snapshots/<id>.json) naming who approved it, when, and a digest
of the inventory.

It is a record and a warning, not a gate, unless the collection sets corpus_approval = "required"
(config/settings.json). The inventory is compared with the latest approval and what was added, removed
or re-scoped since is reported, so a steward can see that documents arrived after the corpus was approved.

With the setting on, refine admits a document only when the latest approval holds it, so a new or
changed file waits in bronze until a steward approves the corpus again. The inventory then also lists
the bronze objects that are not refined yet, or a steward could not approve what is waiting. Narrowing a
document's scope never waits for approval; widening it does. A file an ontology's mapping names is a table and is
governed with the mapping, not here. A removed source needs nothing: bronze keeps
the object, and what was refined stays.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json

from knowledge_store.ingestion.slices.refine import load_doc
from knowledge_store.ingestion.slices.stage_status import bronze_index, bronze_summaries, silver_index
from knowledge_store.kernel.parallel import fan_out
from knowledge_store.platform_services import Store, get_if_present, layout, load_sources, put_json

MAX_NOTE = 500
MAX_BY = 100
KEEP = 20          # approvals listed
MAX_LISTED = 200   # changed documents named in a drift report


def required(lake: Store) -> bool:
    body = get_if_present(lake, layout.CONFIG_SETTINGS)
    return body is not None and json.loads(body).get("corpus_approval") == "required"


def gate(lake: Store) -> dict[str, str] | None:
    """None when approval is not required. Otherwise the documents the latest approval holds, with the scope each had."""
    if not required(lake):
        return None
    last = _latest(lake)
    return {d: v.get("scope", "public") for d, v in ((last or {}).get("documents") or {}).items()}


def held(lake: Store, unrefined, index: dict[str, list[str]]) -> set[str]:
    """Of the documents not refined yet, those waiting for a steward's approval."""
    approved = gate(lake)
    if approved is None:
        return set()
    unrefined = set(unrefined)
    out = {d for d in unrefined if d not in approved}
    widened = [d for d in unrefined & set(approved) if approved[d] != "public"]  # approved as private: read bronze to see if it is public now
    scopes = bronze_summaries(lake, index, widened)
    return out | {d for d in widened if scopes[d]["scope"] == "public"}


def inventory(lake: Store) -> dict:
    """What the collection holds now: its sources and every refined document, and with the gate on the
    bronze objects waiting to be refined."""
    docs = {}
    refined, skipped = silver_index(lake)   # a withdrawn document is still in the corpus: withdrawing is not a change to what was approved
    ids = sorted(refined)
    metas = fan_out(lambda d: load_doc(lake, d), ids)
    for doc_id, meta in zip(ids, metas):
        docs[doc_id] = {"name": meta.get("name") or meta.get("title") or doc_id[:12], "scope": meta.get("scope", "public"),
                        "source": meta.get("source") or ""}
    if required(lake):
        index = bronze_index(lake)
        waiting = set(index) - refined - skipped
        found = bronze_summaries(lake, index, sorted(waiting))
        for doc_id, s in found.items():
            docs[doc_id] = {"name": s["name"], "scope": s["scope"], "source": (s["sources"] or [""])[0]}
    sources = [{"name": s.name, "type": s.type, "scope": s.scope} for s in load_sources(lake)]
    body = json.dumps({"sources": sources, "documents": {d: [v["scope"], v["source"]] for d, v in sorted(docs.items())}},
                      sort_keys=True)
    return {"sources": sources, "documents": docs, "digest": hashlib.sha256(body.encode()).hexdigest(),
            "counts": {"documents": len(docs), "private": sum(1 for v in docs.values() if v["scope"] != "public"),
                       "sources": len(sources)}}


def _key(snapshot_id: str) -> str:
    return f"{layout.CORPUS_SNAPSHOTS}/{snapshot_id}.json"


def approvals(lake: Store) -> list[dict]:
    """The approved snapshots, newest first, without their document lists."""
    keys = sorted((k for k in lake.list(layout.CORPUS_SNAPSHOTS + "/") if k.endswith(".json")), reverse=True)[:KEEP]
    out = []
    for key in keys:
        try:
            rec = json.loads(lake.get(key))
        except ValueError:
            continue
        out.append({k: v for k, v in rec.items() if k != "documents"})
    return out


def _latest(lake: Store) -> dict | None:
    keys = sorted((k for k in lake.list(layout.CORPUS_SNAPSHOTS + "/") if k.endswith(".json")), reverse=True)
    for key in keys:
        try:
            return json.loads(lake.get(key))
        except ValueError:
            continue
    return None


def status(lake: Store) -> dict:
    """The collection's current inventory, the latest approval, and what changed since it."""
    now = inventory(lake)
    last = _latest(lake)
    out = {"current": {"digest": now["digest"], "counts": now["counts"], "sources": now["sources"]},
           "approved": None, "drift": None, "in_sync": False, "approvals": approvals(lake)}
    if last:
        was = last.get("documents") or {}
        added = sorted(set(now["documents"]) - set(was))
        removed = sorted(set(was) - set(now["documents"]))
        rescoped = sorted(d for d in set(was) & set(now["documents"]) if was[d].get("scope") != now["documents"][d]["scope"])
        out["approved"] = {k: v for k, v in last.items() if k != "documents"}
        out["drift"] = {"added": added[:MAX_LISTED], "removed": removed[:MAX_LISTED], "rescoped": rescoped[:MAX_LISTED],
                        "counts": {"added": len(added), "removed": len(removed), "rescoped": len(rescoped)},
                        "names": {d: now["documents"][d]["name"] for d in (added + rescoped)[:MAX_LISTED]}}
        out["in_sync"] = last.get("digest") == now["digest"]
    return out


def changes(lake: Store) -> dict:
    """What was added, removed, changed or given another scope since the latest approval, one row for each document.
    A changed file is the new content of a file the approval held under the same source and name: its id differs
    because its bytes do, so the approval's document is listed as `was`."""
    last = _latest(lake)
    if not last:
        return {"approved": None, "counts": {}, "rows": []}
    was, now = last.get("documents") or {}, inventory(lake)["documents"]
    gone = set(was) - set(now)
    prior = {(was[d].get("source"), was[d].get("name")): d for d in sorted(was)}
    rows, replaced = [], set()
    for d in sorted(set(now) - set(was)):
        old = prior.get((now[d]["source"], now[d]["name"]))
        if old:
            replaced.add(old)
            rows.append({"change": "changed", "doc_id": d, "was": old, **now[d]})
        else:
            rows.append({"change": "added", "doc_id": d, **now[d]})
    rows += [{"change": "removed", "doc_id": d, "name": was[d].get("name"), "source": was[d].get("source"),
              "scope": was[d].get("scope")} for d in sorted(gone - replaced)]
    rows += [{"change": "rescoped", "doc_id": d, "was_scope": was[d].get("scope"), **now[d]}
             for d in sorted(set(was) & set(now)) if was[d].get("scope") != now[d]["scope"]]
    counts = {c: sum(1 for r in rows if r["change"] == c) for c in ("added", "changed", "removed", "rescoped")}
    return {"approved": {k: v for k, v in last.items() if k != "documents"}, "counts": counts,
            "rows": rows[:MAX_LISTED], "truncated": len(rows) > MAX_LISTED}


def approve(lake: Store, *, by: str, note: str = "") -> dict:
    """Record that `by` approves the corpus as it is now."""
    by = " ".join((by or "").split())[:MAX_BY]
    if not by:
        raise ValueError("an approval needs the name of who approves")
    if not isinstance(note, str):
        raise ValueError("the note must be text")
    note = " ".join(note.split())
    if len(note) > MAX_NOTE or any(ord(c) < 32 or ord(c) == 127 for c in note):
        raise ValueError(f"the note must be plain text of at most {MAX_NOTE} characters")
    now = inventory(lake)
    if not now["documents"]:
        raise ValueError("there are no documents to approve yet")
    at = dt.datetime.now(dt.UTC)
    rec = {"id": at.strftime("%Y%m%dT%H%M%S%f"), "at": at.isoformat(timespec="seconds"), "by": by, "note": note,
           "digest": now["digest"], "counts": now["counts"], "sources": now["sources"], "documents": now["documents"]}
    put_json(lake, _key(rec["id"]), rec)
    if required(lake):   # a document whose wider scope was waiting takes it on the next run
        put_json(lake, layout.RESCOPE, {"approval": rec["id"]})
    return {k: v for k, v in rec.items() if k != "documents"}
