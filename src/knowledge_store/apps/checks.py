"""The checks on what gold holds and what is served (docs/design/layers.md), and what extraction took.

A check reads back what the lake holds and passes or fails with the documents that fail, so a person can see
that a promise made when the facts were written still holds. Nothing here writes, and no model is called. The
graph checks are bounded (extraction/slices/gold_checks.py), and one that looked at fewer documents than there
are says so.
"""

from __future__ import annotations

from knowledge_store.apps.layers import chain_states
from knowledge_store.extraction import audit_conformance, audit_provenance, audit_vocabulary, extraction_effort
from knowledge_store.ingestion import bronze_index, bronze_summaries
from knowledge_store.knowledge_graph import audit_scope, projected_documents
from knowledge_store.ontology import versions
from knowledge_store.platform_services import Store

TITLES = {
    "conformance": "Each extracted graph conforms to the core shapes and the version's own",
    "vocabulary": "Every served relationship and attribute is declared by the ontology",
    "provenance": "Every served fact names its model run, its passages and a source version",
    "scope": "Nothing is served as public that its source keeps private",
}


def _attempt(check: str, audit, *args) -> dict:
    """A check whose records cannot be read fails with the reason, so one broken record does not hide the others."""
    try:
        r = audit(*args)
    except Exception as e:  # rdflib raises several kinds of parse error
        r = {"checked": 0, "of": 1, "failed": 1, "failures": [{"doc_id": "", "message": f"the check could not run: {str(e)[:300]}"}]}
    state = "skipped" if not r["of"] else "fail" if r["failed"] else "pass"
    return {"id": check, "title": TITLES[check], "state": state, **r}


def run(lake: Store) -> dict:
    version = versions.active_version(lake)
    if not version:
        return {"version": None, "ok": True, "checks": [], "extraction": None}
    held = sorted(d for d, s in chain_states(lake, version).items() if s == "extracted")
    served, index = projected_documents(lake, version), bronze_index(lake)
    scopes = {d: s["scope"] for d, s in bronze_summaries(lake, index, [d for d in served if d in index]).items()}
    checks = [_attempt("conformance", audit_conformance, lake, version, held),
              _attempt("vocabulary", audit_vocabulary, lake, version, served),
              _attempt("provenance", audit_provenance, lake, version, served, set(index)),
              _attempt("scope", audit_scope, lake, version, scopes)]
    return {"version": version, "ok": all(c["state"] != "fail" for c in checks), "checks": checks,
            "extraction": extraction_effort(lake, version)}
