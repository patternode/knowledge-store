"""Audit what a version serves against the scope of its sources: nothing the projection shows publicly may come
from a document its source keeps private. It reads the projection's own index and writes nothing.
`knowledge-store check` reports it (docs/design/layers.md).
"""

from __future__ import annotations

import json

from knowledge_store.platform_services import Store, get_if_present, layout

MAX_FAILURES = 20


def audit_scope(lake: Store, version: str, source_scope: dict[str, str]) -> dict:
    """source_scope maps a document to the scope its bronze object has, the most restrictive any source gives it.
    A document that bronze does not hold counts as private."""
    docs = json.loads(get_if_present(lake, layout.index_key(version, "docs")) or b"{}")
    passages = json.loads(get_if_present(lake, layout.index_key(version, "passages")) or b"{}")

    def leaks(row: dict, doc_id: str) -> bool:
        return row.get("scope") == "public" and source_scope.get(doc_id, "private") != "public"
    failures = [{"doc_id": d, "message": "served as public, but its source keeps it private"}
                for d, row in sorted(docs.items()) if leaks(row, d)]
    failures += [{"doc_id": p.get("doc"), "message": f"passage {pid} is served as public, but its source keeps the document private"}
                 for pid, p in sorted(passages.items()) if leaks(p, p.get("doc"))]
    return {"checked": len(docs), "of": len(docs), "failed": len({f["doc_id"] for f in failures}),
            "failures": failures[:MAX_FAILURES]}
