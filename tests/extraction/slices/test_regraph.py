"""Regraph: stored gold graphs given the IRIs the collection's naming rule makes, over a local lake and
the deterministic fake model."""

from __future__ import annotations

import pytest

from extraction_spec import TTL
from fake_llm import FakeClient
from knowledge_store.extraction.domain.naming import Naming
from knowledge_store.extraction.slices import extract, regraph
from knowledge_store.ingestion.slices.ingest import ingest
from knowledge_store.ingestion.slices.refine import load_doc, refine_all, silver_doc_ids
from knowledge_store.ontology.slices import versions
from knowledge_store.platform_services import SourceConfig, layout
from knowledge_store.platform_services.adapters.store import LocalStore
from knowledge_store.platform_services.ports import put_json
from knowledge_store.platform_services.slices.config import Profile
from test_extract import ADDITIVE, DOCS, _dir
from test_ingest import FakeSource

PROFILE = Profile(name="Missions", description="Space missions.")


@pytest.fixture
def lake(tmp_path):
    lake = LocalStore(tmp_path / "lake")
    ingest(lake, SourceConfig("docs", "fake"), FakeSource({k: ("1", v.encode()) for k, v in DOCS.items()}))
    refine_all(lake)
    versions.publish(lake, _dir(tmp_path, "v010", TTL), by="test", activate=True)
    extract.extract_all(lake, FakeClient(), "fake", PROFILE)
    return lake


def _ids(lake) -> dict[str, str]:
    return {load_doc(lake, d)["title"]: d for d in silver_doc_ids(lake)}


def _rename(lake, version: str, doc_id: str, old: str, new: str) -> None:
    """Put a graph back to an older identity rule's IRI for a slug."""
    key = layout.graph_key(version, doc_id)
    lake.put(key, lake.get(key).replace(f"{old}>".encode(), f"{new}>".encode()), "application/n-quads")


def _triples(lake, version: str, doc_id: str) -> set:
    ds = regraph._parse(lake.get(layout.graph_key(version, doc_id)))
    return {(s.n3(), p.n3(), o.n3()) for s, p, o in ds.triples((None, None, None))}


def test_graphs_made_under_the_current_rules_are_left_alone(lake):
    p = regraph.plan(lake)
    assert (p.graphs, p.unchanged, p.changed, p.skipped, p.writes) == (3, 3, [], [], {})


def test_a_graph_with_an_old_iri_is_rebuilt_only_when_applied(lake):
    beta = _ids(lake)["Beta"]
    before = _triples(lake, "0.1.0", beta)
    _rename(lake, "0.1.0", beta, "mission-beta", "mission-beta-old")
    stale = lake.get(layout.graph_key("0.1.0", beta))

    p = regraph.plan(lake)
    assert [c["doc_id"] for c in p.changed] == [beta]
    assert lake.get(layout.graph_key("0.1.0", beta)) == stale

    assert regraph.apply(lake, p) == 1
    assert _triples(lake, "0.1.0", beta) == before
    assert regraph.plan(lake).changed == []


def test_two_old_iris_for_one_name_are_reported_as_a_merge(lake):
    ids = _ids(lake)
    _rename(lake, "0.1.0", ids["Alpha"], "agency-nova", "agency-nova-a")
    _rename(lake, "0.1.0", ids["Gamma"], "agency-nova", "agency-nova-b")
    r = regraph.plan(lake).report()
    assert r["entities_before"] == r["entities_after"] + 1
    [m] = r["merged"]
    assert m["iri"].endswith("/agency-nova") and len(m["was"]) == 2 and r["split"] == []


def test_a_delta_graph_follows_the_new_iri_of_the_entity_it_builds_on(lake, tmp_path):
    versions.publish(lake, _dir(tmp_path, "v020", ADDITIVE), by="test", activate=True)
    extract.extract_all(lake, FakeClient(), "fake", PROFILE)
    beta = _ids(lake)["Beta"]
    base, delta = _triples(lake, "0.1.0", beta), _triples(lake, "0.2.0", beta)
    for v in ("0.1.0", "0.2.0"):
        _rename(lake, v, beta, "mission-beta", "mission-beta-old")

    p = regraph.plan(lake)
    assert p.skipped == [] and {(c["version"], c["doc_id"]) for c in p.changed} == {("0.1.0", beta), ("0.2.0", beta)}
    regraph.apply(lake, p)
    assert (_triples(lake, "0.1.0", beta), _triples(lake, "0.2.0", beta)) == (base, delta)


def test_a_delta_document_whose_known_entity_would_split_is_skipped_and_left_alone(lake, tmp_path):
    versions.publish(lake, _dir(tmp_path, "v020", ADDITIVE), by="test", activate=True)
    extract.extract_all(lake, FakeClient(), "fake", PROFILE)
    beta = _ids(lake)["Beta"]
    key = layout.graph_key("0.1.0", beta)
    lines = lake.get(key).decode().splitlines()
    label = next(x for x in lines if '"Mission Beta"' in x and "rdf-schema#label" in x)
    lake.put(key, "\n".join([*lines, label.replace('"Mission Beta"', '"Mission Delta"')]).encode() + b"\n",
             "application/n-quads")
    p = regraph.plan(lake, version="0.2.0")
    assert {(s["version"], s["doc_id"]) for s in p.skipped} == {("0.1.0", beta), ("0.2.0", beta)}
    assert all("would split" in s["reason"] for s in p.skipped) and p.writes == {}


def test_a_document_that_cannot_move_in_one_version_does_not_move_in_any(lake, tmp_path):
    versions.publish(lake, _dir(tmp_path, "v020", ADDITIVE), by="test", activate=True)
    extract.extract_all(lake, FakeClient(), "fake", PROFILE)
    beta = _ids(lake)["Beta"]
    _rename(lake, "0.1.0", beta, "mission-beta", "mission-beta-old")
    key = layout.graph_key("0.2.0", beta)
    lines = lake.get(key).decode().splitlines()
    label = next(x for x in lines if '"Instrument Lux"' in x and "rdf-schema#label" in x)
    lake.put(key, "\n".join([*lines, label.replace('"Instrument Lux"', '"Other Instrument"')]).encode() + b"\n",
             "application/n-quads")
    p = regraph.plan(lake, version="0.2.0")
    assert [s["version"] for s in p.skipped] == ["0.2.0"] and p.writes == {}


def test_triples_that_are_not_about_an_entity_iri_are_kept_as_they_are(lake):
    beta = _ids(lake)["Beta"]
    key = layout.graph_key("0.1.0", beta)
    stale = lake.get(key).replace(b"/passage/", b"/passage/gone-")  # a passage chunked again since
    lake.put(key, stale, "application/n-quads")
    _rename(lake, "0.1.0", beta, "mission-beta", "mission-beta-old")
    regraph.apply(lake, regraph.plan(lake))
    assert b"/passage/gone-" in lake.get(key)


def test_regraph_leaves_the_links_to_be_made_again(lake):
    beta = _ids(lake)["Beta"]
    key = layout.graph_key("0.1.0", beta)
    link = (b'<https://example.org/space/id/entity/Mission/mission-beta-old> <https://w3id.org/knowledge-store/core#namedIn> '
            b'<https://example.org/space/id/passage/x> <https://example.org/space/id/graph/0.1.0/' + beta.encode() + b'/links> .\n')
    lake.put(key, lake.get(key) + link, "application/n-quads")
    _rename(lake, "0.1.0", beta, "mission-beta", "mission-beta-old")
    regraph.apply(lake, regraph.plan(lake))
    assert b"/links> ." not in lake.get(key) and b"namedIn" not in lake.get(key)


def test_a_trial_rule_shows_what_it_would_merge_and_writes_nothing(lake):
    ids = _ids(lake)
    for title in ("Alpha", "Gamma"):   # one agency, written two ways
        name = {"Alpha": "Agency Nova (AN)", "Gamma": "The Agency Nova"}[title]
        key = layout.graph_key("0.1.0", ids[title])
        lake.put(key, lake.get(key).replace(b'"Agency Nova"', f'"{name}"'.encode()), "application/n-quads")
    regraph.apply(lake, regraph.plan(lake))
    exact = regraph.plan(lake).report()
    words = regraph.plan(lake, naming=Naming("words")).report()
    assert exact["merged"] == [] and exact["changed"] == 0
    [m] = words["merged"]
    assert m["labels"] == ["Agency Nova (AN)", "The Agency Nova"] and words["entities_after"] == words["entities_before"] - 1


def test_the_collection_s_equivalences_are_followed(lake):
    put_json(lake, layout.CONFIG_SYNONYMS, {"equivalences": [
        {"class": "SpaceAgency", "term": "Agency Orbis", "prefer": "Agency Nova"}]})
    [m] = regraph.plan(lake).report()["merged"]
    assert m["iri"].endswith("/agency-nova") and m["labels"] == ["Agency Nova", "Agency Orbis"]


def test_an_entity_with_no_label_is_skipped(lake):
    key = layout.graph_key("0.1.0", _ids(lake)["Beta"])
    kept = [ln for ln in lake.get(key).splitlines(keepends=True) if b'"Mission Beta"' not in ln]
    lake.put(key, b"".join(kept), "application/n-quads")
    p = regraph.plan(lake, doc_ids={_ids(lake)["Beta"]})
    assert p.graphs == 1 and "no label held" in p.skipped[0]["reason"]
