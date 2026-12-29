"""What one pipeline run did, item by item: manifests/<job>/<run id>.jsonl.

The collection's status says how many documents a sweep refined or rejected. These rows say which ones,
and why one stopped, so a person can follow a file through the layers after the run is over. A stage that
touched nothing writes nothing, and a record that cannot be written never fails the run it describes.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import uuid
from collections import Counter

from knowledge_store.platform_services.domain import layout
from knowledge_store.platform_services.ports import Store

log = logging.getLogger("run_records")

JOBS = ("ingest", "refine", "extract", "link")
ERRORS = frozenset({"fetch_failed", "unsupported", "parse_failed", "empty", "rejected", "failed"})
KEPT = ("doc_id", "source", "key", "status", "reason", "error", "scope", "passages", "counts", "candidates", "delta")
MAX_TEXT = 500
MAX_ROWS = 5000   # a job, a run: a first load of a large source cannot write an unbounded record


def new_run_id() -> str:
    """Sorts by time."""
    return dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%S-") + uuid.uuid4().hex[:6]


class RunRecorder:
    """Collects the rows of one run, then writes one file for each job that touched anything."""

    def __init__(self, lake: Store, run_id: str | None = None):
        self.lake, self.run_id = lake, run_id or new_run_id()
        self._rows: dict[str, list[dict]] = {}
        self._over: Counter = Counter()

    def add(self, job: str, rows, *, version: str | None = None) -> None:
        if job not in JOBS:
            raise ValueError(f"unknown job {job!r}: one of {', '.join(JOBS)}")
        now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        held = self._rows.setdefault(job, [])
        for r in rows:
            if len(held) >= MAX_ROWS:
                self._over[job] += 1
                continue
            row = {"run_id": self.run_id, "job": job, "at": now, **({"version": version} if version else {})}
            for k in KEPT:
                if r.get(k) is not None:
                    row[k] = r[k][:MAX_TEXT] if isinstance(r[k], str) else r[k]
            held.append(row)

    def counts(self) -> dict[str, dict]:
        """By job: the rows, how many of those kept are errors, and those kept by status."""
        out = {}
        for job, rows in self._rows.items():
            if rows:
                by = Counter(r.get("status", "") for r in rows)
                out[job] = {"rows": len(rows) + self._over[job], "errors": sum(by[s] for s in ERRORS), "statuses": dict(by)}
        return out

    def flush(self) -> list[str]:
        keys = []
        for job, rows in self._rows.items():
            if not rows:
                continue
            key = layout.manifest_key(job, self.run_id)
            try:
                self.lake.put(key, ("\n".join(json.dumps(r, default=str) for r in rows) + "\n").encode(), "application/x-ndjson")
                keys.append(key)
            except Exception:
                log.exception("run record %s could not be written", key)
        return keys


def read_rows(lake: Store, job: str, run_id: str) -> list[dict]:
    key = layout.manifest_key(job, run_id)
    return [json.loads(line) for line in lake.get(key).decode().splitlines() if line.strip()] if lake.exists(key) else []


def run_ids(lake: Store, job: str) -> list[str]:
    """The runs that wrote rows for a job, newest first."""
    prefix = f"{layout.MANIFESTS}/{job}/"
    return sorted((k[len(prefix):-len(".jsonl")] for k in lake.list(prefix) if k.endswith(".jsonl")), reverse=True)
