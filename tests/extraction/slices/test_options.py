"""The collection's extraction options: reuse of entities other documents hold, synonyms and guidance, over a
local lake and scripted replies."""

from __future__ import annotations

import json

import pytest

from extraction_spec import TTL
from fake_llm import FakeClient
from knowledge_store.extraction.domain.shortlist import EntityIndex
from knowledge_store.extraction.slices import extract
from knowledge_store.extraction.slices.options import Options, options_of
from knowledge_store.ingestion.slices.ingest import ingest
from knowledge_store.ingestion.slices.refine import load_doc, load_passages, refine_all, silver_doc_ids
from knowledge_store.ontology.slices import versions
from knowledge_store.platform_services import SourceConfig, layout, load_profile
from knowledge_store.platform_services.adapters.store import LocalStore
from knowledge_store.platform_services.ports import put_json
from test_extract import DOCS, _dir
from test_extractor import Scripted, _resp
from test_ingest import FakeSource


def row(eid, name, *names, docs=1, **more):
    return {"id": eid, "name": name, "names": [name, *names], "docs": docs, **more}


ROWS = [row("nova", "Agency Nova", "Nova", docs=2), row("alpha", "Mission Alpha"), row("kiro", "Kiro"), row("it", "It")]


def test_entities_are_picked_by_whole_words_in_any_form_longest_name_first():
    idx = EntityIndex(ROWS)
    picked = lambda text, cap=10: [e["id"] for e in idx.pick(text, cap)]  # noqa: E731
    assert picked("Kiro. The mission alphas. Agency Nova.") == ["nova", "alpha", "kiro"]
    assert picked("Kiro. Mission Alpha. Agency Nova.", 1) == ["nova"]
    assert picked("Nova") == ["nova"] and picked("Kirov and Novara. It was late.") == []


def projected(label, slug, *, aliases=(), public=None):
    return {"id": f"entity/SpaceAgency/{slug}", "type": "SpaceAgency", "label": label, "aliases": list(aliases),
            "docs": ["d1"], **({"public": public} if public else {})}


def seen(*aliases):
    return {"type": "SpaceAgency", "types": ["SpaceAgency"], "aliases": list(aliases)}


@pytest.fixture
def build(tmp_path):
    def make(entities, scope="public", **options):
        lake = LocalStore(tmp_path / "lake")
        ingest(lake, SourceConfig("docs", "fake", {}, scope=scope),
               FakeSource({k: ("1", v.encode()) for k, v in DOCS.items()}))
        refine_all(lake)
        versions.publish(lake, _dir(tmp_path, "v010", TTL), by="test", activate=True)
        put_json(lake, layout.index_key("0.1.0", "entities"), entities)
        put_json(lake, layout.CONFIG_SETTINGS, {"extraction": options})
        return lake
    return make


def gamma(lake):
    return next(d for d in silver_doc_ids(lake) if load_doc(lake, d)["title"] == "Gamma")


def extracted(lake, reply=None):
    client = Scripted(_resp(reply or {"entities": [], "attributes": [], "relations": [], "candidates": []}))
    [out] = extract.extract_all(lake, client, "m", load_profile(lake), doc_ids=[gamma(lake)])
    return out, client.requests[0]


def test_a_document_reuses_an_entity_it_names(build):
    lake = build([projected("Agency Nova", "agency-nova", public=seen())], reuse_entities=5)
    p = load_passages(lake, gamma(lake))[0].passage_id
    out, sent = extracted(lake, {
        "entities": [{"ref": "e1", "type": "Mission", "name": "Mission Gamma", "passage_ids": [p]}], "candidates": [],
        "attributes": [], "relations": [{"subject": "e1", "predicate": "launchedBy", "object": "k1", "passage_ids": [p]}]})
    assert out["status"] == "extracted" and out["delta"] is False and out["run"]["offered"] == 1
    text = sent["messages"][0]["content"][0]["text"]
    assert '- k1: SpaceAgency "Agency Nova"' in text and "instead of declaring it again" in text
    assert out["reused"]["k1"]["iri"].endswith("/id/entity/SpaceAgency/agency-nova")
    graph = lake.get(layout.graph_key("0.1.0", gamma(lake))).decode()
    named = [ln for ln in graph.splitlines() if "/SpaceAgency/agency-nova>" in ln.split(" ")[0]]
    assert {"label" in ln or "mentionedIn" in ln or "type" in ln for ln in named} == {True} and len(named) == 3


def test_a_reused_entity_with_no_fact_leaves_no_trace(build):
    lake = build([projected("Agency Nova", "agency-nova", public=seen())], reuse_entities=5)
    extracted(lake)
    assert "agency-nova" not in lake.get(layout.graph_key("0.1.0", gamma(lake))).decode()


def test_a_public_document_is_offered_only_what_public_documents_say(build):
    held = [projected("Secret Group", "secret", aliases=["Agency Nova"]),
            projected("Agency Nova", "agency-nova", aliases=["Hush"], public=seen())]
    _, sent = extracted(build(held, reuse_entities=5))
    text = sent["messages"][0]["content"][0]["text"]
    assert "Secret Group" not in text and '"Agency Nova"' in text


def test_a_private_document_is_offered_every_entity(build):
    lake = build([projected("Secret Group", "secret", aliases=["Agency Nova"])], "private", reuse_entities=5)
    assert '"Secret Group"' in extracted(lake)[1]["messages"][0]["content"][0]["text"]


def test_by_default_nothing_is_offered_and_nothing_is_recorded(build):
    lake = build([projected("Agency Nova", "agency-nova", public=seen())])
    assert options_of(lake) == Options()
    out, sent = extracted(lake)
    assert not {"offered", "names", "synonyms", "guidance"} & set(out["run"]) and "reused" not in out
    assert "k1" not in sent["messages"][0]["content"][0]["text"] and "short noun phrase" not in sent["system"][0]["text"]


def test_synonyms_the_document_uses_are_shown_and_the_choices_are_recorded(build):
    lake = build([], names="words", guidance="detailed")
    put_json(lake, layout.CONFIG_SYNONYMS, {"expansions": {"Agency Nova": ["Nova Corp"], "Zeta": ["Z"]}})
    out, sent = extracted(lake)
    text = sent["messages"][0]["content"][0]["text"]
    assert "Agency Nova = Nova Corp" in text and "Zeta" not in text
    assert "short noun phrase" in sent["system"][0]["text"]
    assert out["run"]["names"] == "words" and out["run"]["guidance"] == "detailed"
    assert out["run"]["synonyms"] == load_profile(lake).synonyms.fingerprint


def test_a_delta_still_refers_to_what_the_document_holds(build, tmp_path):
    from test_extract import ADDITIVE
    lake = build([], reuse_entities=5)
    extract.extract_all(lake, FakeClient(), "m", load_profile(lake))
    versions.publish(lake, _dir(tmp_path, "v020", ADDITIVE), by="test", activate=True)
    rows = extract.extract_all(lake, FakeClient(), "m", load_profile(lake))
    assert [r["delta"] for r in rows if r["status"] == "extracted"] and not any("reused" in r for r in rows)


@pytest.mark.parametrize("bad", [{"guidance": "loud"}, {"reuse_entities": -1}, {"names": "fuzzy"}])
def test_an_option_that_makes_no_sense_is_refused(build, bad):
    with pytest.raises(ValueError, match="extraction."):
        options_of(build([], **bad))


def test_the_record_keeps_what_was_reused(build):
    lake = build([projected("Agency Nova", "agency-nova", public=seen())], reuse_entities=5)
    extracted(lake)
    assert json.loads(lake.get(layout.extraction_key("0.1.0", gamma(lake))))["reused"]["k1"]["name"] == "Agency Nova"
