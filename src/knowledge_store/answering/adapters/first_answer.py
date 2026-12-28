"""Makes the fast answer (domain/first_answer.py): one search and one model call, checked in code.

At the fast pace it is the answer. At the progressive pace it is made in a thread beside the agent
(FirstAnswer) and shown until the full answer takes its place: there it never holds up or fails the full
answer, a fault in it is logged, and once the full answer is ready it is dropped if not yet shown.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from contextvars import copy_context
from dataclasses import dataclass, field

from knowledge_store.answering.domain import first_answer as rules
from knowledge_store.answering.domain import grounding, valves

log = logging.getLogger(__name__)

MAX_MODEL_CALLS = 2   # the answer, and one more when the model replies in text and is asked for the structure


@dataclass
class Found:
    """What one fast answer came to: the claims that passed the checks, and how it got there."""
    kept: list = field(default_factory=list)
    passages: dict = field(default_factory=dict)
    gaps: list[str] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    dropped: list[dict] = field(default_factory=list)
    proposed: int = 0
    hits: dict = field(default_factory=dict)
    usage: dict | None = None


class FastAnswer:
    """ask(prompt) -> (GroundedAnswer | None, usage | None) makes the model call, read(ids) reads
    passages back as the caller, screen(claims, passages) -> (kept, dropped) is the guardrail's check."""

    def __init__(self, question: str, collection: str, tools, *, ask: Callable, read: Callable, screen: Callable):
        self.question, self.collection, self.tools = question, collection, tools
        self.ask, self.read, self.screen = ask, read, screen

    def search(self) -> dict:
        return self.tools.call("search_passages", {"collection": self.collection, "query": self.question,
                                                   "limit": valves.FAST_PASSAGES})

    def make(self, hits: dict, wanted: Callable[[], bool] = lambda: True) -> Found:
        """The checked answer from a search's hits. wanted, when it turns false, saves the model call."""
        rows = [p for p in hits.get("passages") or [] if p.get("id")]
        found = Found(hits=hits)
        if not rows or not wanted():
            return found
        result, found.usage = self.ask(rules.prompt(self.question, self.collection, rows, valves.FAST_CHARS))
        if result is None:
            return found
        found.gaps, found.proposed = list(result.gaps), len(result.claims)
        if not result.answerable or not wanted():
            return found
        found.passages = self.read(grounding.cited_ids(result))
        kept, found.failures = grounding.check(result, found.passages)
        found.kept, found.dropped = self.screen(kept[:rules.MAX_CLAIMS], found.passages)
        return found


class FirstAnswer:
    """A fast answer made beside the agent, reported as one step of kind "first" that carries the checked
    claims and their sources for the page, with its own tokens and list price."""

    def __init__(self, fast: FastAnswer, recorder, *, model_id: str | None = None):
        self.fast, self.recorder, self.model_id = fast, recorder, model_id
        self._lock, self._closed = threading.Lock(), False
        self._thread = threading.Thread(target=copy_context().run, args=(self._run,), name="first-answer", daemon=True)

    def start(self) -> "FirstAnswer":
        self._thread.start()
        return self

    def close(self) -> None:
        """The full answer is ready: a first answer not shown by now never is."""
        with self._lock:
            self._closed = True

    def join(self, timeout: float | None = None) -> None:
        self._thread.join(timeout)

    def _run(self) -> None:
        try:
            started = time.monotonic()
            found = self.fast.make(self.fast.search(), lambda: not self._closed)
            if found.kept:
                self._show(found, round(1000 * (time.monotonic() - started)))
        except Exception:  # the full answer does not depend on this one
            log.exception("the first answer failed")

    def _show(self, found: Found, took: int) -> None:
        shown = rules.view(grounding.render(found.kept, found.passages, []))
        with self._lock:
            if not self._closed:
                n = len(found.kept)
                self.recorder.step("first", f"First answer ready, with {n} checked claim{'s' if n != 1 else ''}",
                                   first=shown, took_ms=took, **self._price(found.usage))

    def _price(self, usage: dict | None) -> dict:
        if not usage:
            return {}
        from knowledge_store.answering.slices.workbench import USAGE_KEYS
        from knowledge_store.platform_services import ledger
        kept = {k: int(usage.get(k) or 0) for k in USAGE_KEYS}
        priced = ledger.cost_parts(self.model_id, kept, provider="bedrock") if self.model_id else None
        return {"usage": kept, "usd": priced["usd"] if priced else None}
