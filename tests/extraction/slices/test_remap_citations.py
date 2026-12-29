"""Stored facts follow their passages when a document is cut again (extraction/slices/remap_citations.py)."""

from __future__ import annotations

import json

import pytest

from fake_llm import FakeClient
from knowledge_store.extraction.slices import extract, gold_checks, remap_citations
from knowledge_store.ingestion import bronze_index, load_doc, load_passages
from knowledge_store.ingestion.domain.chunk import chunk_text
from knowledge_store.ingestion.slices.ingest import ingest
from knowledge_store.ingestion.slices.refine import refine_all
from knowledge_store.ontology.slices import versions
from knowledge_store.platform_services import SourceConfig, layout
from knowledge_store.platform_services.adapters.store import LocalStore
from knowledge_store.platform_services.ports import put_json
from extraction_spec import TTL
from test_extract import PROFILE, _dir
from test_ingest import FakeSource

PAD = "The report describes the work in plain words for a reader who is new to it. " * 20
TEXT = (f"# Alpha\n\nMission Alpha was launched by Agency Nova in 2011.\n\n{PAD}\n\n"
        f"# Beta\n\nMission Beta was launched by Agency Orbis in 2014.\n\n{PAD}\n")


@pytest.fixture
def lake(tmp_path):
    lake = LocalStore(tmp_path / "lake")
    ingest(lake, SourceConfig("docs", "fake"), FakeSource({"a.md": ("1", TEXT.encode())}))
    refine_all(lake)
    versions.publish(lake, _dir(tmp_path, "v", TTL), by="test", activate=True)
    return lake


def _doc(lake):
    return next(iter(bronze_index(lake)))


def _cut(lake, passages):
    body = "\n".join(json.dumps(p.to_dict()) for p in passages)
    lake.put(layout.passages_key(_doc(lake)), body.encode())


def _extract(lake):
    assert [r["status"] for r in extract.extract_all(lake, FakeClient(), "fake", PROFILE)] == ["extracted"]


def _record(lake):
    return json.loads(lake.get(layout.extraction_key("0.1.0", _doc(lake))))["result"]


def _sound(lake):
    d = _doc(lake)
    held = {p.passage_id: p.text for p in load_passages(lake, d)}
    provenance = gold_checks.audit_provenance(lake, "0.1.0", [d], {d})
    assert provenance["failed"] == 0, provenance
    assert gold_checks.audit_conformance(lake, "0.1.0", [d])["failed"] == 0
    result = _record(lake)
    for e in result["entities"]:
        assert e["passage_ids"] and all(e["name"] in held[pid] for pid in e["passage_ids"])
    assert all(pid in held for r in result["relations"] for pid in r["passage_ids"])


def test_nothing_moves_while_silver_holds_what_the_facts_cite(lake):
    _extract(lake)
    report = remap_citations.plan(lake).report()
    assert report["documents"] == 1 and report["graphs_changed"] == report["ids_missing"] == 0


def test_an_earlier_cut_is_found_again_and_each_fact_keeps_the_passage_that_states_it(lake):
    d = _doc(lake)
    now = load_passages(lake, d)
    text = load_doc(lake, d)["text"]
    earlier = chunk_text(text, d)
    assert {p.passage_id for p in earlier} != {p.passage_id for p in now}
    _cut(lake, earlier)
    _extract(lake)
    _cut(lake, now)
    before = lake.get(layout.graph_key("0.1.0", d))
    p = remap_citations.plan(lake)
    assert lake.get(layout.graph_key("0.1.0", d)) == before   # a plan writes nothing
    assert p.report()["ids_unresolved"] == 0 and p.citations and p.records
    assert remap_citations.apply(lake, p) == 1
    _sound(lake)
    assert remap_citations.plan(lake).report()["graphs_changed"] == 0


def test_a_reparse_moves_the_facts_of_a_cut_no_chunker_makes_now(lake):
    d = _doc(lake)
    _cut(lake, chunk_text(load_doc(lake, d)["text"], d, target=60, max_chars=100))
    _extract(lake)
    rows, p = remap_citations.reparse(lake)
    assert [r["status"] for r in rows] == ["refined"] and p.report()["graphs_changed"] == 1
    _sound(lake)


def test_after_a_change_of_text_the_facts_follow_the_lines_they_share(lake):
    d = _doc(lake)
    doc = load_doc(lake, d)
    text = "An older reading put this line first.\n\n" + doc["text"]
    put_json(lake, layout.doc_key(d), {**doc, "text": text})
    _cut(lake, chunk_text(text, d))
    _extract(lake)
    remap_citations.reparse(lake, [d])
    assert load_doc(lake, d)["text"] == doc["text"]
    _sound(lake)


def test_a_document_whose_facts_cannot_follow_keeps_its_old_cut(lake):
    d = _doc(lake)
    doc = load_doc(lake, d)
    old = chunk_text("Mission Alpha was launched by Agency Nova in 2011, as another file says.", d)
    put_json(lake, layout.doc_key(d), {**doc, "text": old[0].text})
    _cut(lake, old)
    _extract(lake)
    graph = lake.get(layout.graph_key("0.1.0", d))
    rows, _ = remap_citations.reparse(lake, [d])
    assert rows[0]["status"] == "kept" and [p.text for p in load_passages(lake, d)] == [old[0].text]
    assert lake.get(layout.graph_key("0.1.0", d)) == graph


def test_a_broken_line_in_the_old_cut_is_no_evidence(lake):
    good = load_passages(lake, _doc(lake))[0]
    assert remap_citations._readable(f"{json.dumps(good.to_dict())}\nnot json\n{{}}".encode()) == [good]


def test_without_a_version_there_is_nothing_to_remap(tmp_path):
    assert remap_citations.plan(LocalStore(tmp_path)).report()["documents"] == 0


# --- the checks on the stored facts -----------------------------------------------------------------

def _swap(lake, old, new):
    key = layout.graph_key("0.1.0", _doc(lake))
    body = lake.get(key).decode()
    assert old in body, body[:2000]
    lake.put(key, body.replace(old, new).encode())


def _drop(lake, *words):
    """Take out of the stored graph the statements that hold one of the words."""
    key = layout.graph_key("0.1.0", _doc(lake))
    lines = lake.get(key).decode().splitlines()
    kept = [x for x in lines if not any(w in x for w in words)]
    assert len(kept) < len(lines)
    lake.put(key, "\n".join(kept).encode())


@pytest.mark.parametrize("words, said", [
    (["#extractedBy>"], "does not name the run"), (["#extractedFrom>"], "cites no passage"),
    (["#partOf>"], "not part of the document"), (["#scope>"], "carries no scope"),
    (["#Document>"], "does not carry its content hash"),
])
def test_a_fact_without_its_provenance_is_reported(lake, words, said):
    _extract(lake)
    _drop(lake, *words)
    d = _doc(lake)
    out = gold_checks.audit_provenance(lake, "0.1.0", [d], {d})
    assert out["failed"] == 1 and said in out["failures"][0]["message"]


def test_a_fact_that_cites_a_lost_passage_or_a_lost_file_is_reported(lake):
    _extract(lake)
    d = _doc(lake)
    lake.delete(layout.passages_key(d))
    message = gold_checks.audit_provenance(lake, "0.1.0", [d], set())["failures"][0]["message"]
    assert "no bronze object" in message and "run remap-citations" in message


def test_a_term_the_ontology_does_not_declare_is_reported(lake):
    _extract(lake)
    d = _doc(lake)
    assert gold_checks.audit_vocabulary(lake, "0.1.0", [d])["failed"] == 0
    _swap(lake, "launchedBy>", "funds>")
    out = gold_checks.audit_vocabulary(lake, "0.1.0", [d])
    assert out["failed"] == 1 and "funds" in out["failures"][0]["message"]


def test_a_graph_that_breaks_the_shapes_or_a_version_that_cannot_be_read_is_reported(lake, monkeypatch):
    _extract(lake)
    d = _doc(lake)
    _drop(lake, "#extractedFrom>")
    assert gold_checks.audit_conformance(lake, "0.1.0", [d])["failed"] == 1

    def unreadable(*a):
        raise ValueError("bad turtle")
    monkeypatch.setattr(gold_checks.versions, "load_version", unreadable)
    assert "could not be read" in gold_checks.audit_conformance(lake, "0.1.0", [d])["failures"][0]["message"]
