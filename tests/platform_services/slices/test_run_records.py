"""Platform services slice: what a pipeline run did, item by item."""

from __future__ import annotations

import pytest

from knowledge_store.platform_services.adapters.store import LocalStore
from knowledge_store.platform_services.slices import run_records
from knowledge_store.platform_services.slices.run_records import RunRecorder, read_rows, run_ids


def test_a_run_writes_one_file_for_each_job_that_touched_something(tmp_path):
    lake = LocalStore(tmp_path)
    r = RunRecorder(lake, "20260101T000000-a")
    r.add("ingest", [{"doc_id": "d1", "status": "stored", "secret": "x"}, {"key": "k", "status": "fetch_failed", "error": "e" * 900}])
    r.add("refine", [])
    r.add("extract", [{"doc_id": "d1", "status": "extracted"}], version="0.1.0")
    assert r.counts()["ingest"] == {"rows": 2, "errors": 1, "statuses": {"stored": 1, "fetch_failed": 1}}
    assert "refine" not in r.counts()
    assert r.flush() == ["manifests/ingest/20260101T000000-a.jsonl", "manifests/extract/20260101T000000-a.jsonl"]
    stored, failed = read_rows(lake, "ingest", r.run_id)
    assert stored["doc_id"] == "d1" and stored["run_id"] == r.run_id and "secret" not in stored
    assert len(failed["error"]) == run_records.MAX_TEXT
    assert read_rows(lake, "extract", r.run_id)[0]["version"] == "0.1.0"
    assert read_rows(lake, "refine", r.run_id) == []


def test_runs_are_listed_newest_first(tmp_path):
    lake = LocalStore(tmp_path)
    for i in ("20260101T000000-a", "20260201T000000-b"):
        r = RunRecorder(lake, i)
        r.add("ingest", [{"status": "stored"}])
        r.flush()
    assert run_ids(lake, "ingest") == ["20260201T000000-b", "20260101T000000-a"]
    assert RunRecorder(lake).run_id > "2026"


def test_a_record_is_bounded_and_counts_what_it_left_out(tmp_path, monkeypatch):
    monkeypatch.setattr(run_records, "MAX_ROWS", 2)
    r = RunRecorder(LocalStore(tmp_path))
    r.add("ingest", [{"status": "stored"}] * 5)
    assert r.counts()["ingest"]["rows"] == 5 and r.counts()["ingest"]["statuses"] == {"stored": 2}


def test_an_unknown_job_is_refused_and_a_failed_write_is_not_raised(tmp_path):
    class Full(LocalStore):
        def put(self, *a, **k):
            raise OSError("disk full")
    r = RunRecorder(Full(tmp_path))
    with pytest.raises(ValueError):
        r.add("other", [])
    r.add("ingest", [{"status": "stored"}])
    assert r.flush() == []
