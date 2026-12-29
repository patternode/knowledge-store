"""BC-001 Ingestion: sources, the immutable bronze copies, parsing into silver documents and passages.

This module is the context's contract: other contexts import only the names below.
"""

from knowledge_store.kernel.contract import lazy

_EXPORTS: dict[str, str] = {
    "Passage": "domain.chunk",
    "bronze_index": "slices.stage_status",
    "bronze_objects": "slices.ingest",
    "bronze_record": "slices.stage_status",
    "bronze_summaries": "slices.stage_status",
    "load_doc": "slices.refine",
    "load_passages": "slices.refine",
    "recuts": "domain.chunk",
    "refine_all": "slices.refine",
    "silver_doc_ids": "slices.refine",
    "silver_index": "slices.stage_status",
    "silver_record": "slices.stage_status",
    "skipped_records": "slices.stage_status",
    "stage_inventory": "slices.stage_status",
}

__getattr__, __dir__ = lazy(__name__, _EXPORTS)
