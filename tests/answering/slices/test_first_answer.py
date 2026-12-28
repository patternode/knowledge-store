"""The paces: the fast answer alone, or beside the agent and then replaced by it. Checked like the full
answer at every pace, and beside the agent never able to delay or fail it."""

from __future__ import annotations

import json
import threading

import pytest

pytest.importorskip("pydantic")

from knowledge_store.answering.adapters import agent_app as app
from knowledge_store.answering.adapters import first_answer as adapter
from knowledge_store.answering.domain import first_answer as rules
from knowledge_store.answering.domain import valves
from knowledge_store.answering.domain.grounding import GroundedAnswer
from test_chat_agent import Scripted, Tools, claim, passage_with
from test_review_fixes import mixed  # noqa: F401

QUESTION = "Who launched Mission Alpha?"
USAGE = {"inputTokens": 100, "outputTokens": 20}


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("ANSWER_PACE", "progressive")
    monkeypatch.setenv("AGENT_MODEL_ID", "us.anthropic.claude-sonnet-5")


class Waiting(Scripted):
    """An agent that answers once the first answer has been shown, or after a short wait."""

    def __init__(self, shown, *answers, wait=5):
        super().__init__(*answers)
        self.shown, self.wait = shown, wait

    def __call__(self, prompt):
        self.shown.wait(self.wait)
        return super().__call__(prompt)


def run(root, first, *, private=True, wait=5, guardrail=None, full=None, watch=True):
    """(the full answer, the first steps emitted). first is what the first answer's model returns."""
    shown, emitted = threading.Event(), []

    def on_step(step):
        emitted.append(step)
        if step["kind"] == "first":
            shown.set()

    def ask(prompt):
        if isinstance(first, Exception):
            raise first
        return first, USAGE
    p = passage_with(root, "Mission", private)
    full = full or GroundedAnswer(answerable=True, claims=[claim("The full answer.", p["id"], p["text"][:60])])
    out = app.answer(QUESTION, "m", None, Tools(root, private), agent_factory=lambda: Waiting(shown, full, wait=wait),
                     on_step=on_step if watch else None, ask_first=ask, guardrail=guardrail)
    return out, [s for s in emitted if s["kind"] == "first"]


def good(root, private=True, text="A first claim."):
    p = passage_with(root, "Mission", private)
    return GroundedAnswer(answerable=True, claims=[claim(text, p["id"], p["text"][:60])])


def test_a_checked_first_answer_is_shown_before_the_full_one(mixed, on):  # noqa: F811
    root, _ = mixed
    out, firsts = run(root, good(root))
    assert len(firsts) == 1
    shown = firsts[0]["first"]
    assert shown["claims"][0]["text"] == "A first claim." and shown["sources"][0]["quotes"]
    assert firsts[0]["usage"]["inputTokens"] == 100 and firsts[0]["usd"] > 0
    assert out["claims"][0]["text"] == "The full answer."
    kinds = [s["kind"] for s in out["steps"]]
    assert kinds.index("first") < kinds.index("done")
    assert [s["n"] for s in out["steps"]] == list(range(1, len(kinds) + 1))


def test_it_is_off_by_default_and_needs_a_watcher(mixed, monkeypatch):  # noqa: F811
    root, _ = mixed
    monkeypatch.delenv("ANSWER_PACE", raising=False)
    assert run(root, good(root), wait=0)[1] == []
    monkeypatch.setenv("ANSWER_PACE", "progressive")
    out, _ = run(root, good(root), wait=0, watch=False)   # an evaluation is not changed or charged for it
    assert "first" not in [s["kind"] for s in out["steps"]]


def test_a_claim_whose_quote_is_not_in_its_passage_is_never_shown(mixed, on):  # noqa: F811
    root, _ = mixed
    p = passage_with(root, "Mission")
    bad = GroundedAnswer(answerable=True, claims=[claim("Invented.", p["id"], "words that are in no passage at all")])
    out, firsts = run(root, bad, wait=0.3)
    assert firsts == [] and out["claims"]


@pytest.mark.parametrize("first", [None, GroundedAnswer(answerable=False, claims=[]), RuntimeError("arn:aws:secret")])
def test_no_first_answer_leaves_the_full_one_as_it_was(mixed, on, first):  # noqa: F811
    root, _ = mixed
    out, firsts = run(root, first, wait=0.3)
    assert firsts == [] and out["claims"][0]["text"] == "The full answer." and "error" not in out
    assert "arn:" not in json.dumps(out)


def test_the_guardrail_checks_its_claims_too(mixed, on):  # noqa: F811
    root, _ = mixed

    class Guard:
        def question(self, text):
            return None

        def grounded(self, question, text, sources):
            return text != "A first claim.", 0.1
    out, firsts = run(root, good(root), wait=0.3, guardrail=Guard())
    assert firsts == [] and out["claims"]


def test_a_public_caller_is_not_shown_a_private_passage(mixed, on):  # noqa: F811
    root, _ = mixed
    seen = {p["id"] for p in Tools(root).call("search_passages", {"collection": "m", "query": "Mission", "limit": 12})["passages"]}
    private = next(p for p in Tools(root, True).call("search_passages", {"collection": "m", "query": "Mission", "limit": 12})["passages"]
                   if p["id"] not in seen)
    leak = GroundedAnswer(answerable=True, claims=[claim("Leaked.", private["id"], private["text"][:60])])
    assert run(root, leak, private=False, wait=0.3)[1] == []


class Recorder:
    def __init__(self):
        self.steps = []

    def step(self, kind, title, **extra):
        self.steps.append((kind, title))


def test_a_first_answer_that_comes_late_is_dropped():
    asked, release, rec = threading.Event(), threading.Event(), Recorder()
    passage = {"id": "p1", "text": "The mission was launched by the agency in 1999."}

    class Search:
        def call(self, name, args):
            assert args["limit"] == valves.FAST_PASSAGES
            return {"passages": [passage]}

    def ask(prompt):
        asked.set()
        release.wait(5)
        return GroundedAnswer(answerable=True, claims=[claim("Late.", "p1", "launched by the agency")]), None

    def make():
        fast = adapter.FastAnswer(QUESTION, "m", Search(), ask=ask, read=lambda ids: {"p1": passage},
                                  screen=lambda kept, passages: (kept, []))
        return adapter.FirstAnswer(fast, rec)
    late = make().start()
    assert asked.wait(5)
    late.close()
    release.set()
    late.join(5)
    assert rec.steps == []
    timely = make().start()
    timely.join(5)
    assert rec.steps == [("first", "First answer ready, with 1 checked claim")]


def test_nothing_found_makes_no_model_call():
    class Empty:
        def call(self, name, args):
            return {"passages": []}
    rec = Recorder()
    first = adapter.FirstAnswer(adapter.FastAnswer(QUESTION, "m", Empty(), ask=lambda p: pytest.fail("asked"),
                                                   read=None, screen=None), rec).start()
    first.join(5)
    assert rec.steps == []


def test_the_prompt_keeps_whole_passages_in_rank_order_within_its_size():
    rows = [{"id": f"p{i}", "title": "T", "text": "x" * 100} for i in range(5)]
    text = rules.prompt("Why?", "m", rows, 320)
    assert '"p0"' in text and '"p1"' in text and '"p4"' not in text
    assert '"p0"' in rules.prompt("Why?", "m", rows, 1)   # the best passage always goes in
    assert str(rules.MAX_CLAIMS) in rules.system_prompt()


def test_the_model_call_uses_its_own_model_when_one_is_named(monkeypatch):
    """One structured answer, no tools to look further, and two model calls at most."""
    pytest.importorskip("strands")
    import strands
    made = {}

    class Fake:
        def __init__(self, **kw):
            made.update(kw)
            self.hooks = []

        def add_hook(self, hook, event):
            self.hooks.append(hook)

        def __call__(self, prompt):
            events = [type("E", (), {"cancel": False})() for _ in range(adapter.MAX_MODEL_CALLS + 1)]
            for e in events:
                self.hooks[0](e)
            made["cancelled"] = [bool(e.cancel) for e in events]
            return type("R", (), {"structured_output": "answer"})()
    monkeypatch.setattr(strands, "Agent", Fake)
    monkeypatch.setattr(app, "bedrock_model", lambda model_id=None: f"model:{model_id}")
    monkeypatch.setenv("FAST_MODEL_ID", "small")
    assert app._ask_first(None, "agent-model")("q") == ("answer", None)
    assert made["model"] == "model:small" and made["tools"] == [] and made["cancelled"] == [False, False, True]
    monkeypatch.delenv("FAST_MODEL_ID")
    app._ask_first(None, "agent-model")("q")
    assert made["model"] == "agent-model"


def test_the_portal_writes_the_first_answer_at_once(monkeypatch):
    from knowledge_store.apps import portal_api
    writes = []
    monkeypatch.setattr(portal_api, "state", lambda: type("S", (), {"put_chat": lambda self, i, sub, item: writes.append(len(item["steps"]))})())
    progress = portal_api.Progress({"id": "1", "sub": "s"}, every=3600)
    progress.last = portal_api.time.monotonic()
    progress({"kind": "tool"})
    assert writes == []
    progress({"kind": "first"})
    assert writes == [2]


# --- the fast pace ----------------------------------------------------------------------------------

def fast(root, reply, *, private=True, tools=None, guardrail=None):
    def ask(prompt):
        if isinstance(reply, Exception):
            raise reply
        return reply, USAGE
    return app.answer(QUESTION, "m", None, tools or Tools(root, private), pace="fast", ask_first=ask, guardrail=guardrail,
                      agent_factory=lambda: pytest.fail("the agent ran"))


def test_the_fast_pace_answers_from_one_search_without_the_agent(mixed, on):  # noqa: F811
    root, _ = mixed
    tools = Tools(root, True)
    out = fast(root, good(root), tools=tools)
    assert out["claims"][0]["text"] == "A first claim." and not out["abstained"] and out["pace"] == "fast"
    assert tools.calls == ["search_passages", "read_passages"]
    assert [s["kind"] for s in out["steps"]] == ["tool", "model", "done"]
    assert out["cost"]["usd"] > 0 and out["usage"] == USAGE and out["grounding"]["claims_shown"] == 1


def test_the_fast_pace_still_shows_nothing_unchecked(mixed, on):  # noqa: F811
    root, _ = mixed
    p = passage_with(root, "Mission")
    out = fast(root, GroundedAnswer(answerable=True, claims=[claim("Invented.", p["id"], "words in no passage at all")]))
    assert out["abstained"] and out["claims"] == [] and "Invented" not in out["answer"] and out["grounding"]["failures"]


def test_the_fast_pace_says_what_is_missing(mixed, on):  # noqa: F811
    root, _ = mixed
    out = fast(root, GroundedAnswer(answerable=False, claims=[], gaps=["the launch date"]))
    assert out["abstained"] and out["gaps"] == ["the launch date"] and "error" not in out


def test_a_fault_at_the_fast_pace_is_reported_without_its_text(mixed, on):  # noqa: F811
    root, _ = mixed

    class Down(Tools):
        def call(self, name, args):
            return {"error": "the index is down"}
    out = fast(root, RuntimeError("arn:aws:secret"))
    assert out["error"] == app.FAILED and out["abstained"] and "arn:" not in json.dumps(out)
    out = fast(root, None, tools=Down(root))   # a failed search is a fault, not a "not in the sources"
    assert out["error"] == app.FAILED and [s["kind"] for s in out["steps"]] == ["tool", "error"]


def test_the_pace_is_the_deployments_unless_a_question_names_one(monkeypatch):
    monkeypatch.delenv("ANSWER_PACE", raising=False)
    assert valves.pace() == "thorough"
    monkeypatch.setenv("ANSWER_PACE", " Fast ")
    assert valves.pace() == "fast"
    monkeypatch.setenv("ANSWER_PACE", "quickest")
    assert valves.pace() == "thorough"   # a slip never lowers accuracy
    assert "pace must be" in app.answer("Why?", "m", None, None, pace="quickest")["error"]
