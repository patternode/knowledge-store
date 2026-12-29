"""What moves between the layers and what a person can do about it (docs/design/layers.md): layer status,
withdrawal, approval of the corpus, checks, reruns and cancelling, over a local lake and the fake model."""

from __future__ import annotations

import json

import pytest

from fake_llm import FakeClient
from knowledge_store.apps import checks, cli, layers, rerun, sweep
from knowledge_store.apps.portal_api import document_link
from knowledge_store.extraction.slices.open_facts import facts_key, open_fact_rows
from knowledge_store.ingestion import bronze_index, bronze_summaries, load_passages, silver_doc_ids
from knowledge_store.ingestion.slices import snapshot
from knowledge_store.knowledge_graph.adapters import loading, passages
from knowledge_store.knowledge_graph.slices import walk
from knowledge_store.ontology.slices import versions
from knowledge_store.platform_services import layout, withdrawals
from knowledge_store.platform_services.adapters.store import LocalStore
from knowledge_store.platform_services.ports import put_json
from knowledge_store.platform_services.slices import collections
from test_lifecycle import DOCS
from test_sweep import _source_scope, collection, status

NAME = sorted(DOCS)[0]
NEW = b"# Zeta\n\nMission Zeta was launched by Agency Nova in 2025, after four years of work.\n"


@pytest.fixture
def root(tmp_path):
    root = LocalStore(tmp_path / "lake")
    put_json(root, collections.CONFIG, [{"id": "m"}])
    collection(root, "m")
    sweep.run(root, FakeClient, "fake")
    return root


@pytest.fixture
def lake(root):
    return collections.scoped(root, "m")


def doc(lake, name=NAME):
    index = bronze_index(lake)
    return next(d for d, s in bronze_summaries(lake, index, index).items() if s["name"] == name)


def run(root, **kw):
    return sweep.run(root, FakeClient, "fake", ["m"], **kw)["m"]


def served(lake):
    return set(json.loads(lake.get(layout.index_key(versions.active_version(lake), "docs"))))


def require_approval(lake):
    held = json.loads(lake.get(layout.CONFIG_SETTINGS))
    put_json(lake, layout.CONFIG_SETTINGS, {**held, "corpus_approval": "required"})


def command(root, *args):
    return cli.main(["--lake", str(root.root), "-c", "m", *args])


# --- the layers -------------------------------------------------------------------------------------

def test_the_layers_count_what_each_holds_and_name_what_stopped(root, lake):
    root.put("landing/m/picture.xyz", b"\x00\x01")
    run(root)
    out = layers.layers(lake)
    assert out["bronze"]["objects"] == len(DOCS) + 1 and out["silver"]["documents"] == len(DOCS)
    assert out["gold"]["extracted"] == len(DOCS) and out["gold"]["pending"] == 0
    assert out["served"]["documents"] == len(DOCS) and out["served"]["stale"] is False
    assert [(r["name"], r["layer"], r["status"]) for r in out["stopped"]] == [("picture.xyz", "silver", "unsupported")]


def test_a_collection_that_never_ran_has_empty_layers(tmp_path):
    out = layers.layers(collections.scoped(LocalStore(tmp_path), "m"))
    assert out["version"] is None and out["bronze"]["objects"] == 0 and out["gold"] is None


def test_one_document_is_followed_through_every_layer(lake):
    d = doc(lake)
    out = layers.document(lake, d[:12])
    assert out["doc_id"] == d and out["bronze"]["metas"][0]["name"] == NAME and out["silver"]["document"]
    assert out["served"]["state"] == "served" and out["facts_held_at"] == ["0.1.0"]
    assert {r["job"] for r in out["history"]} == {"ingest", "refine", "extract"}


@pytest.mark.parametrize("ref", ["abc", "0" * 20])
def test_a_document_is_named_by_enough_of_its_id(lake, ref):
    with pytest.raises(ValueError):
        layers.find(lake, ref)


# --- withdraw and restore ---------------------------------------------------------------------------

def test_a_withdrawn_document_leaves_everything_served_and_a_restore_brings_it_back(root, lake):
    d, version = doc(lake), versions.active_version(lake)
    assert withdrawals.withdraw(lake, [d], by="kate", reason="superseded") == [d]
    assert d not in silver_doc_ids(lake) and lake.exists(layout.doc_key(d))
    assert layers.document(lake, d)["served"]["state"] == "leaving" and layers.layers(lake)["served"]["stale"]
    run(root)
    assert d not in served(lake) and layers.document(lake, d)["served"]["state"] == "withdrawn"
    spec, _ = versions.load_version(lake, version)
    assert not any(d in g for g in loading._graphs(lake, version, spec))
    register = json.loads(lake.get(layout.CANDIDATE_REGISTER))
    assert not any(e["doc_id"] == d for t in register["terms"] for e in t["evidence"])
    assert withdrawals.restore(lake, [d], by="kate", note="still needed") == [d]
    run(root)
    assert d in served(lake) and len(served(lake)) == len(DOCS)


def test_a_withdrawal_reaches_what_is_served_before_the_model_is_asked(root, lake):
    d = doc(lake)
    withdrawals.withdraw(lake, [d], by="kate", reason="wrong file")
    root.put("landing/m/zeta.md", NEW)

    class Down:
        def converse(self, **kw):
            raise type("AccessDeniedException", (Exception,), {})("arn:aws:iam::nobody")
    out = sweep.run(root, Down, "fake", ["m"])["m"]
    assert d not in served(lake) and "arn" not in out[-1]["failed"]
    assert status(lake)["model_fault"] == "denied" and "arn" not in json.dumps(status(lake))


def test_a_withdrawn_documents_text_is_closed_to_a_direct_read_at_once(lake):
    d = doc(lake)
    pid = load_passages(lake, d)[0].passage_id
    assert passages.from_silver(lake, [pid], private=True) and document_link(lake, d, True)
    withdrawals.withdraw(lake, [d], by="kate", reason="wrong file")
    assert passages.from_silver(lake, [pid], private=True) == [] and document_link(lake, d, True) is None


def test_the_embedded_passages_and_the_open_facts_leave_a_withdrawn_document_out(lake):
    d, other = doc(lake), doc(lake, sorted(DOCS)[1])
    rows = [{"model": "m", "dim": 1}] + [{"id": f"p-{x[:4]}", "doc": x, "vec": [1.0], "text": "t"} for x in (d, other)]
    lake.put(layout.SILVER_VECTORS, "\n".join(json.dumps(r) for r in rows).encode())
    lake.put(layout.WALK_GRAPH, b"{}")
    lake.put(layout.WALK_VECTORS, b"{}")
    for x in (d, other):
        put_json(lake, facts_key(x), {"doc_id": x, "facts": [{"s": "a", "p": "b", "o": "c", "pid": "p"}]})
    withdrawals.withdraw(lake, [d], by="kate", reason="wrong file")
    passages._vectors.clear()
    walk._cache.clear()
    assert [r["doc"] for r in passages.vectors_of(lake)] == [other]
    assert [r["doc"] for r in walk.load_walk(lake)["passages"].values()] == [other]
    assert [r["doc"] for r in open_fact_rows(lake)] == [other]


def test_a_withdrawn_documents_new_terms_leave_the_candidate_register(root, lake):
    from knowledge_store.ontology.slices.candidates import build_register
    def documents():
        return {e["doc_id"] for t in build_register(lake, "0.1.0")["terms"] for e in t["evidence"]}
    d = sorted(documents())[0]
    withdrawals.withdraw(lake, [d], by="kate", reason="wrong file")
    assert d not in documents()


def test_every_withdrawal_is_logged_with_who_and_why(lake):
    d = doc(lake)
    withdrawals.withdraw(lake, [d], by="kate", reason="superseded")
    assert withdrawals.withdraw(lake, [d], by="kate", reason="superseded") == []
    withdrawals.restore(lake, [d], by="mark", note="  still  needed ")
    assert withdrawals.restore(lake, [d], by="mark") == [] and withdrawals.digest(lake) is None
    log = [json.loads(lake.get(k)) for k in sorted(lake.list(layout.WITHDRAWN + "/_log/"))]
    assert [(r["action"], r["by"]) for r in log] == [("withdraw", "kate"), ("restore", "mark")]
    assert log[0]["reason"] == "superseded" and log[1]["note"] == "still needed"


@pytest.mark.parametrize("ids, reason", [([], "r"), ("x", "r"), (["no"], "r"), ([1], "r"), (["a" * 64], " "), (["a" * 64], None),
                                         (["a" * 64], "x" * 501), ([f"{i:064x}" for i in range(501)], "r")])
def test_a_bad_withdrawal_changes_nothing(lake, ids, reason):
    with pytest.raises(ValueError):
        withdrawals.withdraw(lake, ids, by="kate", reason=reason)
    assert withdrawals.ids(lake) == {}


# --- approval of the corpus -------------------------------------------------------------------------

def test_with_approval_required_a_new_document_waits_until_the_corpus_is_approved(root, lake):
    require_approval(lake)
    snapshot.approve(lake, by="kate")
    root.put("landing/m/zeta.md", NEW)
    run(root)
    new = layout.sha256(NEW)
    assert new in bronze_index(lake) and new not in silver_doc_ids(lake)
    assert snapshot.held(lake, {new}, bronze_index(lake)) == {new}
    assert [r["change"] for r in snapshot.changes(lake)["rows"]] == ["added"]
    snapshot.approve(lake, by="kate", note="zeta checked")
    run(root)
    assert new in served(lake)


def test_making_a_source_private_never_waits_and_making_it_public_does(root, lake):
    require_approval(lake)
    snapshot.approve(lake, by="kate")

    def scopes():
        return {json.loads(lake.get(layout.doc_key(d)))["scope"] for d in silver_doc_ids(lake)}
    _source_scope(lake, "m", "private")
    run(root)
    assert scopes() == {"private"}
    snapshot.approve(lake, by="kate")
    _source_scope(lake, "m", "public")
    run(root)
    assert scopes() == {"private"}
    waiting = layout.sha256(NEW)
    root.put("landing/m/zeta.md", NEW)
    run(root)
    assert waiting not in silver_doc_ids(lake)
    approved = snapshot.approve(lake, by="kate")
    assert approved["counts"]["documents"] == len(DOCS) + 1


# --- checks -----------------------------------------------------------------------------------------

def test_the_checks_pass_on_a_clean_collection_and_count_what_extraction_took(lake):
    out = checks.run(lake)
    assert out["ok"], out
    assert [c["state"] for c in out["checks"]] == ["pass"] * 4 and out["extraction"]["extracted"] == len(DOCS)


def test_a_check_fails_on_what_changed_after_it_was_written(lake):
    d, version = doc(lake), versions.active_version(lake)
    key = layout.index_key(version, "docs")
    meta = layout.bronze_meta_key("docs", d)
    put_json(lake, meta, {**json.loads(lake.get(meta)), "scope": "private"})
    assert d in json.loads(lake.get(key))
    graph = layout.graph_key(version, doc(lake, sorted(DOCS)[1]))
    lake.put(graph, b"not a graph")
    states = {c["id"]: c for c in checks.run(lake)["checks"]}
    assert states["scope"]["state"] == "fail" and states["scope"]["failures"][0]["doc_id"] == d
    assert "could not run" in states["conformance"]["failures"][0]["message"]


def test_there_is_nothing_to_check_before_a_version(tmp_path):
    assert checks.run(collections.scoped(LocalStore(tmp_path), "m"))["ok"]


# --- reruns and cancelling --------------------------------------------------------------------------

def made_by(lake, d):
    return json.loads(lake.get(layout.extraction_key("0.1.0", d)))["run"]["run_id"]


def test_extracting_again_touches_only_the_chosen_document(root, lake):
    d, other = doc(lake), doc(lake, sorted(DOCS)[1])
    was = made_by(lake, d), made_by(lake, other)
    plan = rerun.plan(lake, "extract", [d])
    assert plan["extractions"] == 1 and plan["basis"]["own"] == 1 and plan["usage_high"]["inputTokens"] >= plan["usage"]["inputTokens"]
    run(root, redo=rerun.request(lake, "extract", [d]))
    assert made_by(lake, d) != was[0] and made_by(lake, other) == was[1] and len(served(lake)) == len(DOCS)


def test_a_redo_that_fails_keeps_the_facts_it_had(root, lake):
    d = doc(lake)
    graph = lake.get(layout.graph_key("0.1.0", d))

    class Broken:
        def converse(self, **kw):
            raise ValueError("the answer is not usable")
    sweep.run(root, Broken, "fake", ["m"], redo=rerun.request(lake, "extract", [d]))
    assert lake.get(layout.graph_key("0.1.0", d)) == graph and d in served(lake)
    assert lake.exists(layout.rejected_key("0.1.0", d)) and layers.layers(lake)["gold"]["extracted"] == len(DOCS)


def test_retry_takes_only_the_rejected(root, lake):
    d = doc(lake)
    lake.delete(layout.graph_key("0.1.0", d))
    row = {"doc_id": d, "status": "rejected", "error": "failed validation"}
    put_json(lake, layout.rejected_key("0.1.0", d), row)
    put_json(lake, layout.extraction_key("0.1.0", d), row)
    everything = list(bronze_index(lake))
    assert rerun.plan(lake, "retry_rejected", everything)["extractions"] == 1
    run(root, redo=rerun.request(lake, "retry_rejected", everything))
    assert not lake.exists(layout.rejected_key("0.1.0", d)) and d in served(lake)


def test_reparsing_unchanged_documents_asks_the_model_nothing(root, lake):
    class Unused:
        def converse(self, **kw):
            raise AssertionError("no model call was needed")
    before = {d: made_by(lake, d) for d in bronze_index(lake)}
    out = sweep.run(root, Unused, "fake", ["m"], redo=rerun.request(lake, "reparse", list(before)))["m"]
    assert "failed" not in out[-1] and {d: made_by(lake, d) for d in before} == before


def test_a_reparse_whose_facts_cannot_follow_extracts_the_document_again(root, lake):
    d = doc(lake)
    key, was = layout.graph_key("0.1.0", d), made_by(lake, d)
    lake.put(key, lake.get(key).replace(b"-p000-", b"-p009-"))
    cut = layout.passages_key(d)   # an older cut, whose passage is nowhere in the text held now
    row = {**json.loads(lake.get(cut).splitlines()[0]), "char_start": 10**6, "char_end": 10**6 + 9}
    row["passage_id"] = row["passage_id"].replace("-p000-", "-p009-")
    lake.put(cut, json.dumps(row).encode())
    run(root, redo=rerun.request(lake, "reparse", [d]))
    assert made_by(lake, d) != was and checks.run(lake)["ok"]


def test_serving_can_be_built_again_without_a_document_or_a_model(root, lake):
    lake.delete(layout.index_key("0.1.0", "docs"))
    run(root, redo=rerun.request(lake, "reproject", []))
    assert len(served(lake)) == len(DOCS)


def test_a_document_says_why_it_is_not_served(root, lake):
    d, version = doc(lake), "0.1.0"
    index = json.loads(lake.get(layout.index_key(version, "docs")))
    put_json(lake, layout.index_key(version, "docs"), {k: v for k, v in index.items() if k != d})
    assert layers.document(lake, d)["served"]["state"] == "not_served"
    lake.delete(layout.index_key(version, "summary"))
    lake.delete(layout.index_key(version, "docs"))
    assert layers.document(lake, d)["served"]["state"] == "not_built"
    from knowledge_store.extraction.slices.extract import extract_all
    with pytest.raises(ValueError, match="names its documents"):
        extract_all(lake, None, "fake", None, redo=True)


def test_an_older_releases_lock_counts_until_it_is_stale(root):
    root.put(layout.PIPELINE_LOCK, json.dumps({"owner": "old", "at": 0}).encode())
    assert "m" in sweep.run(root, FakeClient, "fake")


def test_a_bad_rerun_is_refused(root, lake):
    withdrawals.withdraw(lake, [doc(lake)], by="kate", reason="r")
    for stage, ids in [("nope", ["a" * 64]), ("extract", []), ("extract", ["../x"]), ("extract", ["0" * 64]),
                       ("extract", [doc(lake)]), ("extract", [f"{i:064x}" for i in range(501)])]:
        with pytest.raises(ValueError):
            rerun.request(lake, stage, ids)
    with pytest.raises(ValueError, match="one collection"):
        sweep.run(root, FakeClient, "fake", redo={"stage": "extract", "documents": []})


def test_a_cancelled_run_stops_starting_documents_and_the_next_does_the_rest(root, lake):
    for n in range(3):
        root.put(f"landing/m/new{n}.md", NEW.replace(b"Zeta", b"Zeta%d" % n))
    put_json(lake, layout.CONFIG_SETTINGS, {**json.loads(lake.get(layout.CONFIG_SETTINGS)), "extraction_workers": 1})
    real = FakeClient()

    class Cancels:
        def converse(self, **kw):
            sweep.request_cancel(lake, "kate")
            return real.converse(**kw)
    assert sweep.request_cancel(lake) is False   # nothing is running yet
    old, sweep.CancelPoll.__init__.__defaults__ = sweep.CancelPoll.__init__.__defaults__, (0.0,)
    try:
        out = sweep.run(root, Cancels, "fake", ["m"])["m"]
    finally:
        sweep.CancelPoll.__init__.__defaults__ = old
    assert out[-1] == {"cancelled": True} and status(lake)["stage"] == "cancelled"
    assert len(served(lake)) == len(DOCS) + 1 and not lake.exists(layout.PIPELINE_CANCEL)
    run(root)
    assert len(served(lake)) == len(DOCS) + 3


def test_collections_are_locked_apart_and_an_older_releases_lock_stops_them_all(root):
    put_json(root, collections.CONFIG, [{"id": "m"}, {"id": "n"}])
    collection(root, "n", mode="curated")
    assert sweep.acquire(collections.scoped(root, "m"), "other")
    assert list(sweep.run(root, FakeClient, "fake")) == ["n"]
    sweep.release(collections.scoped(root, "m"))
    root.put(layout.PIPELINE_LOCK, b"unreadable")
    assert sweep.run(root, FakeClient, "fake") == {}


# --- the command line -------------------------------------------------------------------------------

def test_the_commands_reach_each_of_these(root, lake, capsys, monkeypatch):
    d = doc(lake)

    def out(*args, code=0):
        capsys.readouterr()
        assert command(root, *args) == code
        return json.loads(capsys.readouterr().out or "null")
    assert out("layers")["silver"]["documents"] == len(DOCS) and out("layers", "--doc", d)["doc_id"] == d
    assert out("check")["ok"]
    assert out("withdraw", d[:12], "--by", "kate", "--reason", "wrong file")["changed"] == [d]
    assert out("restore", d, "--by", "kate")["changed"] == [d]
    out("withdraw", d, "--by", "kate", code=2)   # no reason given
    assert out("corpus", "approve", "--by", "kate")["by"] == "kate"
    status_ = out("corpus", "status")
    assert status_["in_sync"] and status_["required"] is False and status_["changes"] == []
    assert out("rerun", "extract", d)["extractions"] == 1
    assert out("remap-citations")["applied"] is False and out("remap-citations", "--apply")["applied"]
    assert out("cancel") == {"asked": False}
    monkeypatch.setattr(cli, "_client", FakeClient)
    assert "m" in out("rerun", "reproject", "--yes")
    assert out("refine", "--reparse")["refined"] == len(DOCS)
    lake.put(layout.graph_key("0.1.0", d), b"not a graph")
    assert out("check", code=1)["ok"] is False
