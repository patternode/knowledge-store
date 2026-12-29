"""Mention links and the naming rule through the sweep, the projection and the command line."""

from __future__ import annotations

import json

import pytest

from fake_llm import FakeClient
from knowledge_store.apps import checks, cli, sweep
from knowledge_store.extraction.slices import link_mentions, remap_citations
from knowledge_store.ontology.slices import versions
from knowledge_store.platform_services import layout
from knowledge_store.platform_services.adapters.store import LocalStore
from knowledge_store.platform_services.ports import put_json
from knowledge_store.platform_services.slices import collections
from test_lifecycle import DOCS
from test_sweep import collection

FILLER = " The review covered scheduling, staffing, budgets, supplier contracts, safety cases and earlier flights." * 12
REVIEW = {"r.md": "# Review\n\nMission Rho was launched by Agency Nova in 2024." + FILLER
                  + "\n\n## Notes\n\nAgency Orbis read the plans for Planet Kiro." + FILLER}


def configure(lake, **extraction):
    held = json.loads(lake.get(layout.CONFIG_SETTINGS))
    put_json(lake, layout.CONFIG_SETTINGS, {**held, "extraction": extraction})


@pytest.fixture
def root(tmp_path):
    root = LocalStore(tmp_path / "lake")
    put_json(root, collections.CONFIG, [{"id": "m"}])
    configure(collection(root, "m", docs={**DOCS, **REVIEW}), link_mentions=True)
    return root


@pytest.fixture
def lake(root):
    return collections.scoped(root, "m")


def index(lake, name):
    return json.loads(lake.get(layout.index_key(versions.active_version(lake), name)))


def notes(lake, label):
    """The passages served for an entity that hold the review's notes."""
    held = index(lake, "passages")
    e = next(e for e in index(lake, "entities") if e["label"] == label)
    return [p for p in e["passages"] if "read the plans" in held.get(p, {}).get("text", "")]


def cli_out(root, capsys, *args):
    code = cli.main(["--lake", str(root.root), "-c", "m", *args])
    return code, json.loads(capsys.readouterr().out or "null")


def test_the_sweep_links_mentions_and_the_projection_serves_them(root, lake):
    first = sweep.run(root, FakeClient, "fake")["m"][0]
    assert first["links"]["links"] >= 2 and first["links"]["files_changed"] >= 1
    assert notes(lake, "Agency Orbis") and notes(lake, "Planet Kiro")
    assert checks.run(lake)["ok"]
    assert remap_citations.plan(lake).stale == []


def test_a_failure_to_link_is_recorded_and_the_projection_goes_ahead(root, lake, monkeypatch):
    def broken(*_a, **_k):
        raise OSError("no")
    monkeypatch.setattr(link_mentions, "plan", broken)
    first = sweep.run(root, FakeClient, "fake")["m"][0]
    assert "OSError" in first["links_error"] and first["projection"]


def test_links_are_made_and_removed_by_hand(root, lake, capsys):
    configure(lake)
    assert "links" not in sweep.run(root, FakeClient, "fake")["m"][0]
    before = {k: lake.get(k) for k in lake.list("gold/") if k.endswith(".nq")}
    assert cli_out(root, capsys, "link-mentions")[1]["applied"] is False
    assert {k: lake.get(k) for k in before} == before
    assert cli_out(root, capsys, "link-mentions", "--apply")[1]["links"] >= 2
    assert {k: lake.get(k) for k in before} != before
    assert cli_out(root, capsys, "link-mentions", "--remove")[1]["links"] == 0
    assert {k: lake.get(k) for k in before} == before


def test_a_naming_rule_is_tried_first_and_applied_only_once_configured(root, lake, capsys, tmp_path):
    sweep.run(root, FakeClient, "fake")
    same = {"equivalences": [{"class": "SpaceAgency", "term": "Agency Orbis", "prefer": "Agency Nova"}]}
    path = tmp_path / "same.json"
    path.write_text(json.dumps(same), encoding="utf-8")
    trial = cli_out(root, capsys, "regraph", "--synonyms", str(path))[1]
    assert len(trial["merged"]) == 1 and trial["applied"] is False
    assert cli.main(["--lake", str(root.root), "-c", "m", "regraph", "--synonyms", str(path), "--apply"]) == 2
    capsys.readouterr()
    put_json(lake, layout.CONFIG_SYNONYMS, same)
    assert cli_out(root, capsys, "regraph", "--apply")[1]["changed"] >= 1
    sweep.run(root, FakeClient, "fake", ["m"], redo={"stage": "reproject", "documents": []})
    agencies = [e for e in index(lake, "entities") if e["type"] == "SpaceAgency"]
    assert len(agencies) == 1


def test_the_sparql_store_serves_the_links_the_projection_does(root, lake):
    from knowledge_store.knowledge_graph.adapters import index as memory_index
    from knowledge_store.knowledge_graph.adapters import sparql
    from knowledge_store.knowledge_graph.adapters.loading import load_sparql
    sweep.run(root, FakeClient, "fake")
    client = sparql.LocalClient()
    load_sparql(lake, client)
    sparql._cache.clear()
    memory_index._cache.clear()
    store, memory = sparql.load(lake, "m", client), memory_index.load(lake, "m")
    for i, e in memory.entities.items():
        assert (store.entities.get(i)["passages"], store.entities.get(i)["docs"]) == (e["passages"], e["docs"]), i
