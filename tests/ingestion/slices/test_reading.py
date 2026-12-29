"""The documents setting (ingestion/domain/reading.py) through refine: splitting, front matter, links and their gaps."""

from __future__ import annotations

import pytest

from knowledge_store.ingestion import load_doc, load_passages, silver_doc_ids
from knowledge_store.ingestion.domain.reading import Reading, front_matter, links, read_front_matter
from knowledge_store.ingestion.slices.ingest import ingest
from knowledge_store.ingestion.slices.link_gaps import link_gaps
from knowledge_store.ingestion.slices.refine import describe_documents, refine_all
from knowledge_store.platform_services import SourceConfig, layout
from knowledge_store.platform_services.adapters.store import LocalStore
from knowledge_store.platform_services.ports import put_json
from test_ingest import FakeSource

PATTERN = r"/articles/([a-z0-9-]+)"
RETURNS = """---
ID: returns-1
Title: "Returns policy"
published: 14 July 2023
reviewed: 03-04-2024
version: 2.10
owner:
---
# Returns

See [refunds](https://example.org/articles/refunds-7) and [Refunds again](/articles/REFUNDS-7), and
[this page](/articles/returns-1) or [shipping](/articles/shipping). Not [a mail](mailto:x@example.org).
"""
SHIPPING = "# Shipping\n\nOrders leave within two days. See [refunds](/articles/refunds-7) or [stores](/articles/stores-2).\n"
PAGE = "<html><head><title>Fees</title></head><body><h1>Fees</h1><table><tr><th>Fee</th><th>Amount</th></tr><tr><td>Late</td><td>$5</td></tr></table><p>See <a href='/articles/stores-2'>stores</a>.</p></body></html>"
FILES = {"returns.md": RETURNS, "shipping.md": SHIPPING, "fees.html": PAGE}


@pytest.fixture
def lake(tmp_path):
    lake = LocalStore(tmp_path / "lake")
    ingest(lake, SourceConfig("docs", "fake"), FakeSource({k: ("1", v.encode()) for k, v in FILES.items()}))
    return lake


def setting(lake, **documents):
    put_json(lake, layout.CONFIG_SETTINGS, {"documents": documents})


def by_name(lake):
    return {d["name"]: d for d in (load_doc(lake, i) for i in silver_doc_ids(lake))}


def test_without_the_setting_documents_are_read_as_before(lake):
    refine_all(lake)
    docs = by_name(lake)
    assert docs["returns.md"]["title"] == "Returns" and "front_matter" not in docs["returns.md"]["metadata"]
    assert docs["fees.html"]["parser"] == "html@1" and {d["chunker"] for d in docs.values()} == {"chunk@2"}
    assert all("checks" not in d and "links" not in d["metadata"] for d in docs.values())


def test_structure_reads_html_as_markdown_and_keeps_the_table(lake):
    setting(lake, splitting="structure")
    refine_all(lake)
    doc = by_name(lake)["fees.html"]
    assert (doc["parser"], doc["chunker"], doc["title"]) == ("html@2", "chunk@3", "Fees")
    assert "| Fee | Amount |\n| --- | --- |\n| Late | $5 |" in load_passages(lake, doc["doc_id"])[0].text


def test_front_matter_is_kept_conformed_and_what_is_doubtful_is_a_check(lake):
    setting(lake, front_matter=True)
    refine_all(lake)
    doc = by_name(lake)["returns.md"]
    assert doc["title"] == "Returns policy"
    assert doc["metadata"]["front_matter"] == {"id": "returns-1", "title": "Returns policy", "published": "2023-07-14",
                                               "reviewed": "03-04-2024", "version": "2.10", "owner": None}
    assert doc["checks"] == ["reviewed: 03-04-2024 is not a date that can be read only one way"]
    assert by_name(lake)["shipping.md"]["metadata"]["front_matter"] == {}


def test_the_documents_most_linked_to_and_not_held_come_first(lake):
    setting(lake, front_matter=True, link_pattern=PATTERN, splitting="structure")
    refine_all(lake)
    gaps = link_gaps(lake)
    assert [(g["id"], g["linked_from"], g["links"]) for g in gaps] == [("refunds-7", 2, 3), ("stores-2", 2, 2)]
    assert set(gaps[0]["from"]) == {"returns-1", "shipping"} and gaps[0]["text"].lower() == "refunds"


def test_documents_already_refined_are_described_without_being_cut_again(lake):
    refine_all(lake)
    before = {k: lake.get(k) for k in lake.list(layout.SILVER_PASSAGES + "/")}
    setting(lake, front_matter=True, link_pattern=PATTERN)
    assert {r["status"] for r in describe_documents(lake)} == {"would_describe"}
    assert by_name(lake)["returns.md"]["title"] == "Returns"
    assert {r["status"] for r in describe_documents(lake, apply=True)} == {"described"}
    doc = by_name(lake)["returns.md"]
    assert doc["title"] == "Returns policy" and [x["id"] for x in doc["metadata"]["links"]] == ["refunds-7", "shipping"]
    assert before == {k: lake.get(k) for k in lake.list(layout.SILVER_PASSAGES + "/")}
    assert {r["status"] for r in describe_documents(lake, apply=True)} == {"unchanged"}


def test_a_document_that_cannot_be_described_is_reported_and_left(lake):
    refine_all(lake)
    docs = by_name(lake)
    put_json(lake, layout.doc_key(docs["returns.md"]["doc_id"]), {**docs["returns.md"], "text": "other"})
    for name, gone in (("shipping.md", True), ("fees.html", False)):
        for k in [k for k in lake.list(layout.BRONZE) if docs[name]["doc_id"] in k]:
            if gone:
                lake.delete(k)
            elif k.endswith("meta.json"):
                lake.put(k, lake.get(k).replace(b'".html"', b'".zip"').replace(b"text/html", b"application/zip"))
    rows = {r["doc_id"]: r["status"] for r in describe_documents(lake, apply=True)}
    assert [rows[docs[n]["doc_id"]] for n in ("returns.md", "shipping.md", "fees.html")] == ["text_differs", "no_bronze", "parse_failed"]


@pytest.mark.parametrize("bad", [{"splitting": "other"}, {"link_pattern": "("}, {"link_pattern": "/a/"}, {"colour": 1}])
def test_a_setting_that_cannot_be_used_stops_refine_before_any_document(lake, bad):
    setting(lake, **bad)
    with pytest.raises(ValueError, match="documents"):
        refine_all(lake)
    assert silver_doc_ids(lake) == []


def test_a_setting_without_a_value_takes_its_default():
    assert Reading.of({"link_pattern": None, "splitting": "structure"}) == Reading(splitting="structure")
    assert Reading.of(None) == Reading()


@pytest.mark.parametrize("text", ["", "no block", "---\nid: 1\nnever closed", "---\n" + "a: b\n" * 100 + "---"])
def test_a_text_without_a_closed_block_has_no_front_matter(text):
    assert read_front_matter(text) == {}


def test_front_matter_edges():
    assert read_front_matter("\ufeff---\nA: 'x'\n  nested: no\nplain\n...\n") == {"a": "x"}
    assert front_matter("---\nversion: draft\n---")[1] == ["version: draft is not a number"]


def test_links_are_read_in_linear_time():
    assert links("[" * 50_000 + "a](" * 1000, PATTERN) == []
