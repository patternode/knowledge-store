"""Ingest: every configured source -> bronze.

For each item an adapter lists: if its (key, version) was stored before, skip it without
reading it. Otherwise fetch the bytes, content-address them (sha256), and write the bronze
object and its meta.json unless that content is already there. The same file uploaded under
two names is one bronze object with two _seen records.

A source's scope is a rule about its content now, not when it was first read: when the configured scope
changes, every object the source ever delivered takes it (rescope_source), listed today or not.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from dataclasses import dataclass

from knowledge_store.ingestion.ports import SourceAdapter
from knowledge_store.platform_services import layout
from knowledge_store.platform_services import SourceConfig
from knowledge_store.platform_services import Store, put_json

log = logging.getLogger("ingest")


@dataclass
class IngestStats:
    listed: int = 0
    skipped: int = 0
    stored: int = 0
    duplicate: int = 0
    failed: int = 0

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def ingest(lake: Store, source: SourceConfig, adapter: SourceAdapter, *,
           limit: int | None = None) -> tuple[IngestStats, list[dict]]:
    """Every item the source's adapter lists, into bronze. The adapter is built by the caller
    (ingestion.adapters.registry.ingest_source builds it from the source's type)."""
    stats, rows = IngestStats(), []
    rescope_source(lake, source)
    for item in adapter.items():
        if limit is not None and stats.stored + stats.duplicate >= limit:
            break
        stats.listed += 1
        seen = layout.seen_key(source.name, item.key)
        if item.version and lake.exists(seen):
            prior = json.loads(lake.get(seen))
            if prior.get("version") == item.version:
                stats.skipped += 1
                continue
        try:
            data = adapter.fetch(item)
        except Exception as e:  # one bad item never stops a source
            stats.failed += 1
            rows.append({"source": source.name, "key": item.key, "status": "fetch_failed", "error": repr(e)[:500]})
            log.warning("%s: fetch %s failed: %r", source.name, item.key, e)
            continue
        digest = layout.sha256(data)
        meta_key = layout.bronze_meta_key(source.name, digest)
        if lake.exists(meta_key):
            stats.duplicate += 1
            status = "duplicate"
            # The same bytes under a second name stay one object. Bind has to see every name:
            # the first upload is often not the path the mapping names.
            meta = json.loads(lake.get(meta_key))
            keys = list(dict.fromkeys([*(meta.get("source_keys") or [meta.get("source_key")]), item.key]))
            if keys != meta.get("source_keys"):
                meta["source_keys"] = keys
                put_json(lake, meta_key, meta)
        else:
            ext = item.extension()
            if lake.exists(layout.doc_key(digest)):   # another source delivered these bytes; the scopes may differ
                put_json(lake, layout.RESCOPE, {"source": source.name, "scope": source.scope})
            lake.put(layout.bronze_content_key(source.name, digest, ext), data,
                     item.content_type or "application/octet-stream")
            put_json(lake, meta_key, {
                "doc_id": digest, "source": source.name, "adapter": source.type, "scope": source.scope,
                "source_key": item.key, "source_uri": item.uri, "source_version": item.version,
                "source_keys": [item.key],
                "name": item.name, "ext": ext, "content_type": item.content_type, "bytes": len(data),
                "metadata": item.metadata, "fetched_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            })
            stats.stored += 1
            status = "stored"
        put_json(lake, seen, {"key": item.key, "version": item.version, "doc_id": digest})
        rows.append({"source": source.name, "key": item.key, "doc_id": digest, "status": status})
    return stats, rows


def rescope_source(lake: Store, source: SourceConfig) -> int:
    """Give the source's bronze objects its configured scope, and return how many changed. The marker
    of the scope they carry is written last, so an interrupted change is done again; layout.RESCOPE is
    written first, so the layers after bronze follow even if this run stops here."""
    marker = layout.source_scope_key(source.name)
    held = json.loads(lake.get(marker)).get("scope") if lake.exists(marker) else None
    if held == source.scope:
        return 0
    metas = {k: json.loads(lake.get(k)) for k in lake.list(f"{layout.BRONZE}/{source.name}/") if k.endswith("/meta.json")}
    if metas:   # with no marker, the later layers may be behind too: this lake is older than the marker
        put_json(lake, layout.RESCOPE, {"source": source.name, "scope": source.scope})
    changed = {k: m for k, m in metas.items() if m.get("scope", "public") != source.scope}
    for key, meta in changed.items():
        put_json(lake, key, {**meta, "scope": source.scope})
    put_json(lake, marker, {"scope": source.scope})
    if changed:
        log.info("%s: %d documents are now %s", source.name, len(changed), source.scope)
    return len(changed)


def bronze_objects(lake: Store) -> dict[str, dict]:
    """doc_id -> meta for every bronze object. For a duplicate the first source wins, except in scope:
    content that any source holds as private is private."""
    out: dict[str, dict] = {}
    for key in lake.list(layout.BRONZE + "/"):
        if key.startswith(layout.SEEN + "/") or not key.endswith("/meta.json"):
            continue
        meta = json.loads(lake.get(key))
        meta["content_key"] = key.rsplit("/", 1)[0] + "/content" + meta["ext"]
        held = out.setdefault(meta["doc_id"], meta)
        if meta.get("scope") == "private":
            held["scope"] = "private"
    return out
