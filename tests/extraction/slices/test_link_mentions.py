"""Link: each entity tied to the passages whose text names it, over a local lake and the deterministic fake model.

Mission Delta's document has a second section that names Agency Nova and Planet Kiro and states no fact, so no entity
cites it: the link step should reach it from both.
"""

from __future__ import annotations

import pytest
from rdflib import Dataset

from extraction_spec import TTL
from fake_llm import FakeClient
from knowledge_store.extraction.slices import extract, link_mentions
from knowledge_store.ingestion.slices.ingest import ingest
from knowledge_store.ingestion.slices.refine import load_doc, load_passages, refine_all, silver_doc_ids
from knowledge_store.ontology import KL
from knowledge_store.ontology.slices import versions
from knowledge_store.platform_services import SourceConfig, layout
from knowledge_store.platform_services.adapters.store import LocalStore
from knowledge_store.platform_services.slices.config import Profile
from test_extract import DOCS, _dir
from test_ingest import FakeSource

PROFILE = Profile(name="Missions", description="Space missions.")
FILLER = " The review covered scheduling, staffing, budgets, supplier contracts, safety cases and the lessons from earlier flights." * 3
PUBLIC = {**DOCS,
          "delta.md": ("# Delta\n\nMission Delta was launched by Agency Nova in 2022." + FILLER +
                       "\n\n## Review\n\nAgency Nova reviewed the plans for Planet Kiro with Agency Orbis." + FILLER),
          "visitor.md": "# Visitor\n\nThe visit to Agency Hush was short." + FILLER}
PRIVATE = {"secret.md": "# Secret\n\nMission Zeta was launched by Agency Hush in 2020." + FILLER}
NOVA = "entity/SpaceAgency/agency-nova"


@pytest.fixture
def lake(tmp_path):
    lake = LocalStore(tmp_path / "lake")
    ingest(lake, SourceConfig("pub", "fake", {}, scope="public"), FakeSource({k: ("1", v.encode()) for k, v in PUBLIC.items()}))
    ingest(lake, SourceConfig("priv", "fake", {}, scope="private"), FakeSource({k: ("1", v.encode()) for k, v in PRIVATE.items()}))
    refine_all(lake)
    versions.publish(lake, _dir(tmp_path, "v010", TTL), by="test", activate=True)
    extract.extract_all(lake, FakeClient(), "fake", PROFILE)
    return lake


def _doc(lake, title: str) -> str:
    return next(d for d in silver_doc_ids(lake) if load_doc(lake, d)["title"] == title)


def _links(lake, doc_id: str) -> set[tuple[str, str]]:
    ds = Dataset(default_union=True)
    ds.parse(data=lake.get(layout.graph_key("0.1.0", doc_id)).decode(), format="nquads")
    return {(str(s).rsplit("/", 1)[-1], str(o).rsplit("/", 1)[-1]) for s, o in ds.subject_objects(KL.namedIn)}


def _review_passage(lake, doc_id: str) -> str:
    return next(p.passage_id for p in load_passages(lake, doc_id) if "reviewed the plans" in p.text)


def test_a_passage_no_fact_cites_is_linked_to_the_entities_its_text_names(lake):
    delta = _doc(lake, "Delta")
    review = _review_passage(lake, delta)
    p = link_mentions.plan(lake)
    assert link_mentions.apply(lake, p) >= 1
    assert {("agency-nova", review), ("planet-kiro", review)} <= {(e, pid) for e, pid in _links(lake, delta)}
    assert p.report()["passages_no_fact_cites_now_linked"] >= 1


def test_the_facts_the_model_wrote_are_kept_byte_for_byte(lake):
    delta = _doc(lake, "Delta")
    before = lake.get(layout.graph_key("0.1.0", delta))
    link_mentions.apply(lake, link_mentions.plan(lake))
    after = lake.get(layout.graph_key("0.1.0", delta))
    assert after != before and layout.without_links(after) == before


def test_the_links_sit_in_their_own_named_graph_beside_the_facts(lake):
    delta = _doc(lake, "Delta")
    link_mentions.apply(lake, link_mentions.plan(lake))
    ds = Dataset()
    ds.parse(data=lake.get(layout.graph_key("0.1.0", delta)).decode(), format="nquads")
    graphs = {str(g.identifier) for g in ds.graphs() if len(g)}
    assert len(graphs) == 2 and {g for g in graphs if g.endswith(layout.LINKS_GRAPH)}


def test_a_rerun_changes_nothing(lake):
    link_mentions.apply(lake, link_mentions.plan(lake))
    again = link_mentions.plan(lake)
    assert again.writes == {}


def test_an_entity_is_not_linked_to_a_passage_it_already_cites(lake):
    alpha = _doc(lake, "Alpha")
    cited = {p.passage_id for p in load_passages(lake, alpha) if "Agency Nova" in p.text}
    link_mentions.apply(lake, link_mentions.plan(lake))
    assert not {(e, pid) for e, pid in _links(lake, alpha) if e == "agency-nova" and pid in cited}


def test_a_public_passage_is_not_linked_by_a_name_only_a_private_document_states(lake):
    visitor = _doc(lake, "Visitor")
    assert "agency-hush" in lake.get(layout.graph_key("0.1.0", _doc(lake, "Secret"))).decode()  # the entity exists
    assert "Agency Hush" in " ".join(p.text for p in load_passages(lake, visitor))
    link_mentions.apply(lake, link_mentions.plan(lake))
    assert not {e for e, _ in _links(lake, visitor)} & {"agency-hush"}


def test_a_private_passage_may_be_linked_by_any_name(lake):
    p = link_mentions.plan(lake)
    link_mentions.apply(lake, p)
    assert p.report()["entities_linked"] >= 1  # the private document is scanned like any other


def test_only_the_asked_for_documents_are_written(lake):
    delta = _doc(lake, "Delta")
    p = link_mentions.plan(lake, doc_ids={_doc(lake, "Alpha")})
    assert delta not in {k.rsplit("/", 1)[-1][:-3] for k in p.writes}


def test_the_links_come_out_again_when_the_names_they_rest_on_are_gone(lake):
    delta = _doc(lake, "Delta")
    original = lake.get(layout.graph_key("0.1.0", delta))
    link_mentions.apply(lake, link_mentions.plan(lake, max_passages=0))
    assert lake.get(layout.graph_key("0.1.0", delta)) == original  # every entity is "too common": nothing to link
    link_mentions.apply(lake, link_mentions.plan(lake))
    link_mentions.apply(lake, link_mentions.plan(lake, max_passages=0))
    assert lake.get(layout.graph_key("0.1.0", delta)) == original  # and links written before are taken away


def test_a_document_with_no_passages_file_is_skipped_and_reported(lake):
    delta = _doc(lake, "Delta")
    lake.delete(layout.passages_key(delta))
    p = link_mentions.plan(lake)
    assert [s["doc_id"] for s in p.skipped] == [delta]
