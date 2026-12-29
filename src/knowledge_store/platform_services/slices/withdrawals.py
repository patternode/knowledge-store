"""Documents a steward withdrew from a collection (docs/design/layers.md).

A withdrawal is a record, not a deletion: bronze, silver and gold keep the document, so a restore brings it
back. While it is withdrawn the document is left out of extraction, discovery, the candidate terms, the
projection, the SPARQL store, the embedded passages, the walk and the Knowledge Base passages. Its text is
closed to a direct read at once; the rest follows when the next run projects again, and the projection keeps
a digest of the withdrawn set so the sweep knows when it is behind.

A purge, which erases a document from every layer for good, is a separate process and is not done here.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re

from knowledge_store.platform_services.domain import layout
from knowledge_store.platform_services.ports import Store, put_json

MAX_REASON = 500
MAX_BY = 100
MAX_DOCUMENTS = 500
DOC_ID = re.compile(r"[0-9a-f]{64}")


def _key(doc_id: str) -> str:
    return f"{layout.WITHDRAWN}/{doc_id}.json"


def ids(lake: Store) -> dict[str, dict]:
    """document id -> the record of who withdrew it, when and why."""
    out = {}
    for key in lake.list(layout.WITHDRAWN + "/"):
        name = key[len(layout.WITHDRAWN) + 1:]
        if name.endswith(".json") and DOC_ID.fullmatch(name[:-5]):
            out[name[:-5]] = json.loads(lake.get(key))
    return out


def digest(lake: Store) -> str | None:
    """A fingerprint of the withdrawn set, or None when nothing is withdrawn."""
    held = sorted(ids(lake))
    return hashlib.sha256(json.dumps(held).encode()).hexdigest() if held else None


def _clean(doc_ids) -> list[str]:
    if not isinstance(doc_ids, list) or not doc_ids or not all(isinstance(d, str) for d in doc_ids):
        raise ValueError("name the documents as a list of document ids")
    out = list(dict.fromkeys(doc_ids))
    if len(out) > MAX_DOCUMENTS:
        raise ValueError(f"at most {MAX_DOCUMENTS} documents at a time")
    bad = [d for d in out if not DOC_ID.fullmatch(d)]
    if bad:
        raise ValueError(f"not a document id: {bad[0][:80]!r}")
    return out


_last_stamp = dt.datetime.min.replace(tzinfo=dt.UTC)


def _next_stamp() -> str:
    """A log key that sorts in the order of the calls, even where the clock is too coarse to tell two apart."""
    global _last_stamp
    now = dt.datetime.now(dt.UTC)
    _last_stamp = now if now > _last_stamp else _last_stamp + dt.timedelta(microseconds=1)
    return _last_stamp.strftime("%Y%m%dT%H%M%S%f")


def _log(lake: Store, action: str, doc_id: str, by: str, at: str, reason: str, note: str = "") -> None:
    stamp = _next_stamp()
    put_json(lake, f"{layout.WITHDRAWN}/_log/{stamp}-{action}-{doc_id[:12]}.json",
             {"action": action, "doc_id": doc_id, "by": by, "at": at, "reason": reason, **({"note": note} if note else {})})


def withdraw(lake: Store, doc_ids, *, by: str, reason: str) -> list[str]:
    """Withdraw each document that is not already withdrawn, and return those that were. A reason is required."""
    docs = _clean(doc_ids)
    reason = (reason or "").strip() if isinstance(reason, str) else ""
    if not reason:
        raise ValueError("say why the document is withdrawn")
    if len(reason) > MAX_REASON:
        raise ValueError(f"the reason is at most {MAX_REASON} characters")
    held, now, done = ids(lake), dt.datetime.now(dt.UTC).isoformat(timespec="seconds"), []
    for d in docs:
        if d in held:
            continue
        put_json(lake, _key(d), {"doc_id": d, "by": by[:MAX_BY], "at": now, "reason": reason})
        _log(lake, "withdraw", d, by[:MAX_BY], now, reason)
        done.append(d)
    return done


def restore(lake: Store, doc_ids, *, by: str, note: str = "") -> list[str]:
    """Bring back each document that is withdrawn, and return those that were. The note is optional and goes in the log."""
    docs = _clean(doc_ids)
    note = " ".join(note.split()) if isinstance(note, str) else ""
    if len(note) > MAX_REASON:
        raise ValueError(f"the note is at most {MAX_REASON} characters")
    held, now, done = ids(lake), dt.datetime.now(dt.UTC).isoformat(timespec="seconds"), []
    for d in docs:
        if d not in held:
            continue
        lake.delete(_key(d))
        _log(lake, "restore", d, by[:MAX_BY], now, held[d].get("reason", ""), note)
        done.append(d)
    return done
