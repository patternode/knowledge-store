"""The approved corpus (ingestion/slices/snapshot.py): what changed since it, and what an approval must say."""

from __future__ import annotations

import pytest

from knowledge_store.ingestion import bronze_index
from knowledge_store.ingestion.domain.chunk import recuts
from knowledge_store.ingestion.slices import snapshot
from knowledge_store.ingestion.slices.ingest import ingest
from knowledge_store.ingestion.slices.refine import refine_all
from knowledge_store.platform_services import SourceConfig, layout, withdrawals
from knowledge_store.platform_services.adapters.store import LocalStore
from knowledge_store.platform_services.ports import put_json
from test_ingest import FakeSource

FILES = {"a.md": ("1", b"# A\n\nAlpha."), "b.md": ("1", b"# B\n\nBeta.")}


@pytest.fixture
def lake(tmp_path):
    lake = LocalStore(tmp_path / "lake")
    put_json(lake, layout.CONFIG_SETTINGS, {"corpus_approval": "required"})
    bring(lake, FILES)
    return lake


def bring(lake, files, scope="public"):
    ingest(lake, SourceConfig("docs", "fake", scope=scope), FakeSource(files))
    refine_all(lake, approved=snapshot.gate(lake))


def test_nothing_is_refined_before_the_first_approval(lake):
    assert snapshot.required(lake) and snapshot.gate(lake) == {}
    assert snapshot.changes(lake) == {"approved": None, "counts": {}, "rows": []}
    out = snapshot.status(lake)
    assert out["approved"] is None and out["current"]["counts"]["documents"] == 2


def test_a_new_version_of_a_file_is_a_change_and_a_file_gone_is_a_removal(lake):
    snapshot.approve(lake, by="kate")
    refine_all(lake, approved=snapshot.gate(lake))
    bring(lake, {**FILES, "a.md": ("2", b"# A\n\nAlpha, corrected.")})
    old = layout.sha256(FILES["a.md"][1])
    row = next(r for r in snapshot.changes(lake)["rows"] if r["change"] == "changed")
    assert row["was"] == old and row["name"] == "a.md"
    gone = layout.sha256(FILES["b.md"][1])
    lake.delete(layout.doc_key(gone))
    lake.delete(layout.passages_key(gone))
    for k in [k for k in lake.list(layout.BRONZE) if gone in k]:
        lake.delete(k)
    rows = {r["change"]: r for r in snapshot.changes(lake)["rows"]}
    assert rows["removed"]["doc_id"] == gone
    out = snapshot.status(lake)
    assert not out["in_sync"] and out["drift"]["counts"]["removed"] == 2   # the replaced document is one


def test_a_document_approved_as_private_waits_again_once_it_is_public(tmp_path):
    lake = LocalStore(tmp_path / "lake")
    put_json(lake, layout.CONFIG_SETTINGS, {"corpus_approval": "required"})
    bring(lake, FILES, scope="private")
    snapshot.approve(lake, by="kate")
    index = bronze_index(lake)
    assert snapshot.held(lake, set(index), index) == set()
    for k in [k for k in lake.list(layout.BRONZE) if k.endswith("meta.json")]:
        lake.put(k, lake.get(k).replace(b'"private"', b'"public"'))
    assert snapshot.held(lake, set(index), index) == set(index)


def test_an_unreadable_snapshot_is_passed_over_for_the_one_before(lake):
    first = snapshot.approve(lake, by="kate")
    lake.put(f"{layout.CORPUS_SNAPSHOTS}/9999.json", b"not json")
    assert [a["id"] for a in snapshot.approvals(lake)] == [first["id"]] and len(snapshot.gate(lake)) == 2
    lake.delete(f"{layout.CORPUS_SNAPSHOTS}/{first['id']}.json")
    assert snapshot.gate(lake) == {}


@pytest.mark.parametrize("given", [{"by": " "}, {"by": "kate", "note": 3}, {"by": "kate", "note": "x" * 5000},
                                   {"by": "kate", "note": "a\x00b"}])
def test_an_approval_names_a_person_and_takes_a_plain_note(lake, given):
    with pytest.raises(ValueError):
        snapshot.approve(lake, **given)


def test_an_empty_collection_cannot_be_approved(tmp_path):
    with pytest.raises(ValueError, match="no documents"):
        snapshot.approve(LocalStore(tmp_path), by="kate")


def test_a_run_for_chosen_documents_refuses_one_bronze_does_not_hold(lake):
    with pytest.raises(ValueError, match="no bronze document"):
        refine_all(lake, doc_ids=["0" * 64])


def test_empty_text_has_no_earlier_cut():
    assert recuts("  \n", "d", "text@1") == []


def test_a_restore_note_has_a_limit(lake):
    with pytest.raises(ValueError):
        withdrawals.restore(lake, [next(iter(bronze_index(lake)))], by="kate", note="x" * 501)


def test_without_the_setting_nothing_waits(tmp_path):
    lake = LocalStore(tmp_path / "lake")
    bring(lake, FILES)
    assert snapshot.gate(lake) is None and snapshot.held(lake, {"any"}, {}) == set()
