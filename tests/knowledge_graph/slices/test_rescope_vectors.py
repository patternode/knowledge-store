"""Knowledge graph slice: the saved vectors take a document's new scope and keep their vectors."""

from __future__ import annotations

import json

from knowledge_store.knowledge_graph.slices.embed import read_vectors, rescope_vectors
from knowledge_store.platform_services import layout, put_json
from knowledge_store.platform_services.adapters.store import LocalStore


def test_each_passage_takes_its_documents_scope_and_keeps_its_vector(tmp_path):
    lake = LocalStore(tmp_path)
    assert rescope_vectors(lake) == 0
    rows = [{"model": "m", "dim": 1}, {"id": "p1", "doc": "d1", "scope": "public", "vec": [1.0]},
            {"id": "p2", "doc": "gone", "scope": "public", "vec": [0.5]}]
    lake.put(layout.SILVER_VECTORS, "\n".join(json.dumps(r) for r in rows).encode())
    put_json(lake, layout.doc_key("d1"), {"doc_id": "d1", "scope": "private"})
    assert rescope_vectors(lake) == 2   # a document with no record is private, as in the projection
    header, held = read_vectors(lake)
    assert header == rows[0] and [r["scope"] for r in held] == ["private", "private"] and held[0]["vec"] == [1.0]
    assert rescope_vectors(lake) == 0
