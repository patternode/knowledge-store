"""Bring the gold graphs' ks:scope into step with silver, after a source's scope changed.

A document's graph states its scope once, on its ks:Document node, and the SPARQL store answers with it.
Scope is a rule about who may read, not a fact the model extracted, so a change rewrites that one
statement in each published version's graph and extracts nothing again.
"""

from __future__ import annotations

from knowledge_store.ingestion import load_doc
from knowledge_store.ontology import KL, versions
from knowledge_store.platform_services import Store, layout

SCOPES = ("public", "private")


def rescope_graphs(lake: Store) -> int:
    """How many graphs were rewritten. A document with no silver record is private, as the projection has it."""
    changed, scopes = 0, {}
    for version in versions.published_versions(lake):
        for key in lake.list(f"{layout.gold_prefix(version)}/graph/"):
            if not key.endswith(".nq"):
                continue
            doc_id = layout.doc_id_from_key(key)
            if doc_id not in scopes:
                scopes[doc_id] = load_doc(lake, doc_id).get("scope", "public") if lake.exists(layout.doc_key(doc_id)) else "private"
            body = before = lake.get(key)
            for other in SCOPES:
                body = body.replace(f'<{KL.scope}> "{other}"'.encode(), f'<{KL.scope}> "{scopes[doc_id]}"'.encode())
            if body != before:
                lake.put(key, body, "application/n-quads")
                changed += 1
    return changed
