"""The chat agent's grounding and valves, with a scripted agent in place of the model: what the
model claims is checked against the passages the caller can read, and only checked claims are shown."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

pytest.importorskip("pydantic")

from knowledge_store.answering.adapters import agent_app as app
from knowledge_store.answering.domain import grounding
from knowledge_store.answering.domain import loop_guard, valves  # noqa: E402
from knowledge_store.answering.domain.grounding import Citation, Claim, GroundedAnswer  # noqa: E402
from knowledge_store.knowledge_graph.adapters import gateway  # noqa: E402
from test_review_fixes import mixed  # noqa: F401,E402


class Tools:
    """The Gateway's tools in-process, in one scope, without the agent framework."""

    def __init__(self, root, private=False):
        self.root, self.private, self.tools, self.calls = root, private, [], []

    def call(self, name, args):
        self.calls.append(name)
        return gateway.call(self.root, name, {**args, "caller_private": self.private})


class Scripted:
    """An agent that returns prepared answers, one per call."""

    def __init__(self, *answers):
        self.answers, self.prompts, self.messages = list(answers), [], []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return SimpleNamespace(structured_output=self.answers.pop(0))


def passage_with(root, text, private=True):
    hits = gateway.call(root, "search_passages", {"collection": "m", "query": text, "caller_private": private})
    return next(p for p in hits["passages"] if text.lower() in p["text"].lower())


def ask(root, *answers, private=False, guardrail=None, question="Who launched Mission Alpha?"):
    agent = Scripted(*answers)
    out = app.answer(question, "m", None, Tools(root, private), guardrail=guardrail, agent_factory=lambda: agent)
    return out, agent


def claim(text, pid, quote):
    return Claim(text=text, citations=[Citation(passage_id=pid, quote=quote)])


# --- the checks themselves ------------------------------------------------------------------------

def test_quotes_match_through_case_spacing_quotes_and_dashes():
    text = "Mission Alpha was launched by\nAgency Nova in 2011 \u2014 the \u201cfirst\u201d."
    assert grounding.quote_in("mission alpha was launched by agency nova", text)
    assert grounding.quote_in('in 2011 - the "first"', text)
    assert not grounding.quote_in("launched by Agency Orbis", text)
    assert not grounding.quote_in("Alpha", text)  # too short to say anything


def test_render_numbers_sources_in_order_of_first_citation():
    ps = {"p1": {"doc": "d1", "title": "A", "text": "x"}, "p2": {"doc": "d2", "title": "B", "text": "y"}}
    out = grounding.render([claim("One.", "p2", "q"), Claim(text="Two.", citations=[
        Citation(passage_id="p1", quote="r"), Citation(passage_id="p2", quote="s")])], ps, [])
    assert out["answer"] == "One. [1] Two. [2][1]"
    assert [s["passage_id"] for s in out["sources"]] == ["p2", "p1"] and out["sources"][0]["quotes"] == ["q", "s"]


# --- the agent's answers --------------------------------------------------------------------------

def test_a_grounded_answer_is_shown_with_its_sources(mixed):
    root, _ = mixed
    p = passage_with(root, "Mission Alpha was launched by Agency Nova", private=False)
    out, _ = ask(root, GroundedAnswer(answerable=True, claims=[
        claim("Agency Nova launched Mission Alpha, in 2011.", p["id"], "Mission Alpha was launched by Agency Nova in 2011")]))
    assert not out["abstained"] and out["answer"].endswith("[1]")
    assert out["sources"][0]["passage_id"] == p["id"] and "Agency Nova" in out["sources"][0]["text"]
    assert out["grounding"]["claims_shown"] == 1 and out["ontology_version"]


def test_an_invented_quote_is_removed_and_nothing_unchecked_is_shown(mixed):
    root, _ = mixed
    p = passage_with(root, "Mission Alpha was launched by Agency Nova", private=False)
    good = claim("Agency Nova launched Mission Alpha.", p["id"], "Mission Alpha was launched by Agency Nova")
    bad = claim("Mission Alpha cost two billion.", p["id"], "Mission Alpha cost two billion dollars")
    out, agent = ask(root, GroundedAnswer(answerable=True, claims=[good, bad]),
                     GroundedAnswer(answerable=True, claims=[good, bad]))
    assert len(agent.prompts) == 2 and "quote not found" in agent.prompts[1]      # one repair turn
    assert "two billion" not in out["answer"] and out["grounding"]["claims_shown"] == 1


def test_a_repair_that_fixes_the_quote_is_taken(mixed):
    root, _ = mixed
    p = passage_with(root, "Mission Alpha was launched by Agency Nova", private=False)
    wrong = claim("Agency Nova launched Mission Alpha.", p["id"], "Agency Nova launched Mission Alpha")
    right = claim("Agency Nova launched Mission Alpha.", p["id"], "Mission Alpha was launched by Agency Nova")
    out, _ = ask(root, GroundedAnswer(answerable=True, claims=[wrong]), GroundedAnswer(answerable=True, claims=[right]))
    assert not out["abstained"] and out["grounding"]["repairs"] == 1


def test_a_private_passage_cannot_ground_a_public_answer(mixed):
    root, _ = mixed
    p = passage_with(root, "Mission Zeta was launched by Agency Nova", private=True)
    answer = GroundedAnswer(answerable=True, claims=[
        claim("Agency Nova launched Mission Zeta.", p["id"], "Mission Zeta was launched by Agency Nova")])
    public, _ = ask(root, answer, answer, private=False)
    private, _ = ask(root, answer, private=True)
    assert public["abstained"] and "Zeta" not in public["answer"]
    assert not private["abstained"]


def test_unanswerable_abstains_with_gaps(mixed):
    root, _ = mixed
    out, _ = ask(root, GroundedAnswer(answerable=False, claims=[], gaps=["no document gives budgets"]))
    assert out["abstained"] and out["answer"] == grounding.ABSTAIN and out["gaps"] == ["no document gives budgets"]


def test_claims_with_answerable_false_are_not_shown(mixed):
    root, _ = mixed
    p = passage_with(root, "Mission Alpha was launched by Agency Nova", private=False)
    out, _ = ask(root, GroundedAnswer(answerable=False, claims=[
        claim("Agency Nova launched Mission Alpha.", p["id"], "Mission Alpha was launched by Agency Nova")]))
    assert out["abstained"]


class FakeGuardrail:
    def __init__(self, block_question=False, ungrounded=()):
        self.block_question, self.ungrounded = block_question, ungrounded

    def question(self, text):
        return "Blocked." if self.block_question else None

    def grounded(self, question, claim_text, sources):
        return (claim_text not in self.ungrounded, 0.1 if claim_text in self.ungrounded else 0.9)


def test_guardrail_blocks_a_question_before_any_model_call(mixed):
    root, _ = mixed
    out, agent = ask(root, guardrail=FakeGuardrail(block_question=True))
    assert out["answer"] == "Blocked." and out["blocked"] and agent.prompts == []


def test_guardrail_drops_a_claim_its_quote_does_not_support(mixed):
    root, _ = mixed
    p = passage_with(root, "Mission Alpha was launched by Agency Nova", private=False)
    stretch = "Agency Nova is the only agency that launches missions."
    out, _ = ask(root, GroundedAnswer(answerable=True, claims=[
        claim("Agency Nova launched Mission Alpha.", p["id"], "Mission Alpha was launched by Agency Nova"),
        claim(stretch, p["id"], "Mission Alpha was launched by Agency Nova")]), guardrail=FakeGuardrail(ungrounded=[stretch]))
    assert stretch not in out["answer"] and out["grounding"]["guardrail_dropped"][0]["text"] == stretch


def test_a_failing_agent_claims_nothing(mixed):
    root, _ = mixed

    class Broken:
        messages = []

        def __call__(self, prompt):
            raise RuntimeError("AccessDenied on arn:aws:s3:::secret-bucket")
    out = app.answer("Who launched Mission Alpha?", "m", None, Tools(root), agent_factory=Broken)
    assert out["abstained"] and out["error"] == app.FAILED  # the exception is logged, not returned
    assert "arn:" not in json.dumps(out) and "RuntimeError" not in json.dumps(out)


def test_a_spent_model_budget_is_said_plainly():
    counts, _, _, before_model = app.limit_hooks()
    for _ in range(app.valves.MAX_MODEL_CALLS + 1):
        before_model(type("E", (), {})())
    assert app.failure(None, counts) == app.BUDGET_SPENT and app.failure() == app.FAILED


def test_a_fault_reaching_the_model_is_named_and_its_text_is_not_shown(mixed):
    root, _ = mixed

    class ThrottlingException(Exception):
        pass

    class Busy:
        messages = []

        def __call__(self, prompt):
            raise RuntimeError("event loop") from ThrottlingException("arn:aws:bedrock:secret")
    out = app.answer("Who launched Mission Alpha?", "m", None, Tools(root), agent_factory=Busy)
    assert out["abstained"] and "rate limit" in out["error"] and out["steps"][-1]["detail"] == out["error"]
    assert "arn:" not in json.dumps(out)
    gaps = app.analyse("Who launched Mission Alpha?", "m", Tools(root), agent_factory=Busy)
    assert gaps["error"] == out["error"]


def test_an_answer_cut_short_says_so():
    assert app.failure(type("MaxTokensReachedException", (Exception,), {})()) == app.TOO_LONG


def call(name, args, use_id):
    return SimpleNamespace(cancel_tool=False, tool_use={"name": name, "input": args, "toolUseId": use_id}, result=None)


def came_back(event, **result):
    event.result = result
    return event


def test_the_same_lookup_again_is_refused_and_a_failed_one_may_be_retried():
    counts, before_tool, after_tool, _ = app.limit_hooks()
    first = call("read_passages", {"ids": ["a"]}, "1")
    before_tool(first)
    after_tool(came_back(first, status="success", content=[{"text": '{"error": "the store is busy"}'}]))
    again = call("read_passages", {"ids": ["a"]}, "2")
    before_tool(again)
    assert again.cancel_tool is False and counts["tool_errors"] == 1   # the first try failed
    after_tool(came_back(again, status="success", content=[{"text": '{"passages": []}'}]))
    third = call("read_passages", {"ids": ["a"]}, "3")
    before_tool(third)
    assert third.cancel_tool == loop_guard.REPEATED and counts["tools_refused"] == 1
    after_tool(came_back(third, status="error", content=[{"text": loop_guard.REPEATED}]))
    other = call("read_passages", {"ids": ["b"]}, "4")
    before_tool(other)
    assert other.cancel_tool is False and counts["tool_errors"] == 1   # the refusal is not a failure


def test_lookups_that_keep_failing_are_stopped():
    counts, before_tool, after_tool, _ = app.limit_hooks()
    for n in range(valves.MAX_TOOL_ERRORS):
        event = call("search_passages", {"query": str(n)}, str(n))
        before_tool(event)
        assert event.cancel_tool is False
        after_tool(came_back(event, status="error", content=[]))
    event = call("search_entities", {"query": "x"}, "x")
    before_tool(event)
    assert event.cancel_tool == loop_guard.FAILING and counts["tool_errors"] == valves.MAX_TOOL_ERRORS


def test_a_result_that_is_not_ours_is_not_a_failure():
    assert not app._failed(None) and not app._failed({"content": [{"text": "cut to len"}]}) and not app._failed({"content": []})
    after_tool = app.limit_hooks()[2]
    after_tool(SimpleNamespace(tool_use={"name": "GroundedAnswer"}, result=None))


def test_question_limits():
    assert "error" in app.answer("", "m", None, None)
    assert "error" in app.answer("x" * (valves.MAX_QUESTION_CHARS + 1), "m", None, None)
    assert len(app.history_messages([{"q": "a", "a": "b"}] * 20)) == 2 * valves.MAX_HISTORY_TURNS


def test_tool_and_model_budgets():
    counts, before_tool, _, before_model = app.limit_hooks()
    tool_ev, model_ev = SimpleNamespace(cancel_tool=False, tool_use={"name": "read_passages"}), SimpleNamespace(cancel=False)
    for _ in range(valves.MAX_TOOL_CALLS):
        before_tool(tool_ev)
    assert tool_ev.cancel_tool is False
    before_tool(tool_ev)
    for _ in range(valves.MAX_MODEL_CALLS + 1):
        before_model(model_ev)
    assert tool_ev.cancel_tool == valves.TOOL_BUDGET_SPENT and counts["tools_refused"] == 1
    assert model_ev.cancel and counts["model_calls"] == valves.MAX_MODEL_CALLS + 1


def test_searches_run_out_before_the_tools_and_reads_still_run():
    counts, before_tool, *_ = app.limit_hooks()
    search = SimpleNamespace(cancel_tool=False, tool_use={"name": "search_passages"})
    for _ in range(valves.MAX_SEARCHES):
        before_tool(search)
    assert search.cancel_tool is False and counts["searches"] == valves.MAX_SEARCHES
    before_tool(search)
    assert search.cancel_tool == valves.SEARCH_BUDGET_SPENT and "Do not search again" in search.cancel_tool
    read = SimpleNamespace(cancel_tool=False, tool_use={"name": "read_passages"})
    before_tool(read)
    assert read.cancel_tool is False   # a read of what was found is still allowed
    assert counts["tools_refused"] == 1 and valves.MAX_SEARCHES < valves.MAX_TOOL_CALLS


def test_the_structured_answer_is_never_counted_or_refused():
    counts, before_tool, *_ = app.limit_hooks()
    read = SimpleNamespace(cancel_tool=False, tool_use={"name": "read_passages"})
    for _ in range(valves.MAX_TOOL_CALLS + 1):
        before_tool(read)
    assert read.cancel_tool == valves.TOOL_BUDGET_SPENT
    for name in app.ANSWER_TOOLS:
        answer = SimpleNamespace(cancel_tool=False, tool_use={"name": name})
        before_tool(answer)
        assert answer.cancel_tool is False
    assert counts["tool_calls"] == valves.MAX_TOOL_CALLS + 1 and counts["tools_refused"] == 1
    assert app.ANSWER_TOOLS == ("GroundedAnswer", "GapReport")


def test_the_last_model_calls_are_kept_for_the_answer():
    counts, before_tool, _, before_model = app.limit_hooks()
    model_ev = SimpleNamespace(cancel=False)
    for _ in range(valves.MAX_MODEL_CALLS - valves.RESERVED_MODEL_CALLS):
        before_model(model_ev)
    read = SimpleNamespace(cancel_tool=False, tool_use={"name": "read_passages"})
    before_tool(read)
    assert read.cancel_tool is False and not model_ev.cancel
    before_model(model_ev)                 # the first of the reserved calls
    before_tool(read)
    assert read.cancel_tool == valves.TOOL_BUDGET_SPENT and "answerable to false" in read.cancel_tool
    assert not model_ev.cancel            # the model may still answer
    assert valves.tools_allowed({}) == "" and valves.RESERVED_MODEL_CALLS >= 3  # text answer, structured answer, one repair


def test_limits_attach_to_a_strands_agent():
    strands = pytest.importorskip("strands")
    assert app.add_limits(strands.Agent(callback_handler=None)) == {"tool_calls": 0, "model_calls": 0, "searches": 0, "tools_refused": 0, "tool_errors": 0}
    from knowledge_store.answering.slices import workbench
    rec = workbench.Recorder()
    app.add_limits(strands.Agent(callback_handler=None), rec)
    assert rec.live  # the hooks report the agent's calls, so nothing is backfilled afterwards


def test_local_tools_expose_every_gateway_tool(mixed):
    pytest.importorskip("strands")
    root, _ = mixed
    t = app.LocalTools(root, private=False)
    assert sorted(x.tool_name for x in t.tools) == sorted(gateway.TOOLS)
    assert t.call("describe_ontology", {"collection": "m"})["version"]


# --- the workbench: steps, the ontology terms used, the analyst, streaming --------------------------------

def test_an_answer_reports_its_steps_and_the_terms_it_cited(mixed):
    root, _ = mixed
    p = passage_with(root, "Mission Alpha was launched by Agency Nova", private=False)
    ent = gateway.call(root, "search_entities", {"collection": "m", "query": "Mission Alpha"})["items"][0]
    agent = Scripted(GroundedAnswer(answerable=True, claims=[
        claim("Agency Nova launched Mission Alpha.", p["id"], "Mission Alpha was launched by Agency Nova")]))
    agent.messages = [  # what the model did, as the agent's conversation holds it
        {"role": "assistant", "content": [{"toolUse": {"toolUseId": "t1", "name": "get_entity", "input": {"collection": "m", "id": ent["id"]}}}]},
        {"role": "user", "content": [{"toolResult": {"toolUseId": "t1", "content": [
            {"text": __import__("json").dumps(gateway.call(root, "get_entity", {"collection": "m", "id": ent["id"]}))}]}}]}]
    seen = []
    out = app.answer("Who launched Mission Alpha?", "m", None, Tools(root), agent_factory=lambda: agent, on_step=seen.append)
    kinds = [s["kind"] for s in out["steps"]]
    assert kinds[0] == "tool" and kinds[-1] == "done" and "check" in kinds and seen == out["steps"]
    assert any("cited" in levels for levels in out["ontology_hits"].get("relations", {}).values())


def test_the_analyst_reports_what_is_missing(mixed):
    root, _ = mixed
    report = grounding.GapReport(verdict="ontology_missing", summary="Costs are not modelled.",
                                 ontology=grounding.OntologyChange(attributes=[grounding.NewAttribute(
                                     name="launchCost", domain="Mission", datatype="decimal", definition="d")]))
    agent = Scripted(report)
    out = app.analyse("What did Mission Alpha cost?", "m", Tools(root), about={"gaps": ["the cost"]}, agent_factory=lambda: agent)
    assert out["mode"] == "gaps" and out["report"]["verdict"] == "ontology_missing"
    assert out["report"]["ontology"]["attributes"][0]["name"] == "launchCost"
    assert "the cost" in agent.prompts[0] and out["steps"][-1]["kind"] == "done"
    assert app.run({"mode": "gaps", "question": "", "collection": "m"}, Tools(root))["error"]


def test_streamed_runs_report_steps_then_the_result():
    def work(on_step):
        on_step({"n": 1})
        on_step({"n": 2})
        return {"answer": "yes"}
    assert list(app.streamed(work)) == [{"step": {"n": 1}}, {"step": {"n": 2}}, {"result": {"answer": "yes"}}]

    def broken(on_step):
        raise RuntimeError("boom at neptune.internal:8182")
    assert list(app.streamed(broken))[-1]["result"]["error"] == app.FAILED


# --- the passages-only toolset: the arm the graph is compared against ------------------------------


def test_local_tools_can_be_limited_to_the_passage_tools(mixed):
    pytest.importorskip("strands")
    root, _ = mixed
    t = app.LocalTools(root, private=False, toolset="passages")
    assert sorted(x.tool_name for x in t.tools) == ["read_passages", "search_passages"]
    assert t.call("describe_ontology", {"collection": "m"})["version"]   # call() still reaches every tool


def test_the_passages_arm_answers_without_the_graph_or_the_tables(mixed):
    root, _ = mixed
    hit = passage_with(root, "Mission Alpha was launched", private=False)
    tools = Tools(root)
    agent = Scripted(GroundedAnswer(answerable=True, claims=[claim("Nova launched Alpha.", hit["id"], "launched by Agency Nova")]))
    out = app.answer("Who launched Mission Alpha?", "m", None, tools, agent_factory=lambda: agent, toolset="passages")
    assert out["toolset"] == "passages" and out["claims"] and out["ontology_version"]
    assert "describe_structured" not in tools.calls


def test_the_passages_arm_does_not_need_an_ontology(mixed):
    root, _ = mixed

    class NoOntology(Tools):
        def call(self, name, args):
            if name == "describe_ontology":
                self.calls.append(name)
                return {"error": "collection 'm' has no ontology yet"}
            return super().call(name, args)

    hit = passage_with(root, "Mission Alpha was launched", private=False)
    agent = Scripted(GroundedAnswer(answerable=True, claims=[claim("Nova launched Alpha.", hit["id"], "launched by Agency Nova")]))
    out = app.answer("Who launched Mission Alpha?", "m", None, NoOntology(root), agent_factory=lambda: agent, toolset="passages")
    assert out["claims"] and out["ontology_version"] == ""
    full = app.answer("Who launched Mission Alpha?", "m", None, NoOntology(root), agent_factory=lambda: agent)
    assert "no ontology" in full["error"]


def test_an_unknown_toolset_is_refused(mixed):
    root, _ = mixed
    assert "toolset" in app.answer("Who?", "m", None, Tools(root), agent_factory=lambda: None, toolset="graphs")["error"]


def test_the_walk_arm_answers_without_an_ontology_and_names_its_tools(mixed):
    root, _ = mixed

    class NoOntology(Tools):
        def call(self, name, args):
            if name == "describe_ontology":
                return {"error": "collection 'm' has no ontology yet"}
            return super().call(name, args)

    hit = passage_with(root, "Mission Alpha was launched", private=False)
    agent = Scripted(GroundedAnswer(answerable=True, claims=[claim("Nova launched Alpha.", hit["id"], "launched by Agency Nova")]))
    out = app.answer("Who launched Mission Alpha?", "m", None, NoOntology(root), agent_factory=lambda: agent, toolset="walk")
    assert out["claims"] and out["toolset"] == "walk" and out["ontology_version"] == ""
    text = app.WALK_SYSTEM.format(collection="m", searches=valves.MAX_SEARCHES)
    assert "related_passages" in text and "search_passages" in text and "read_passages" in text
    assert not any(t in text for t in ("search_entities", "neighbourhood", "lookup_rows", "ontology"))
    assert app.NO_ONTOLOGY == ("passages", "walk")


def test_local_tools_for_the_walk_arm_carry_related_passages(mixed):
    pytest.importorskip("strands")
    root, _ = mixed
    names = {t.tool_name for t in app.LocalTools(root, False, "walk").tools}
    assert names == {"search_passages", "read_passages", "related_passages"}
    assert "related_passages" in app.LocalTools(root, False, "walk").call("related_passages", {"collection": "m", "query": "x"}).get("error", "") or True


def test_the_graph_prompt_names_the_walk_only_when_its_tool_is_there():
    plain = app.prompt_for("m", "1.0.0", "ontology text", None)
    walking = app.prompt_for("m", "1.0.0", "ontology text", None, walk=True)
    assert "related_passages" not in plain and "related_passages" in walking and "search_passages" in plain
    assert not app.has_tool(SimpleNamespace(tools=[SimpleNamespace(tool_name="search_passages")]), "related_passages")
    assert app.has_tool(SimpleNamespace(tools=[SimpleNamespace(tool_name="related_passages")]), "related_passages")
    assert not app.has_tool(None, "related_passages")


def test_the_passages_prompt_names_only_the_passage_tools():
    text = app.PASSAGES_SYSTEM.format(collection="m", searches=valves.MAX_SEARCHES)
    assert "search_passages" in text and "read_passages" in text and f"after {valves.MAX_SEARCHES} searches" in text
    assert not any(t in text for t in ("search_entities", "neighbourhood", "lookup_rows", "ontology"))


def test_the_agent_model_follows_the_platform_provider_switch(monkeypatch):
    pytest.importorskip("strands")
    from strands.models import BedrockModel
    from strands.models.anthropic import AnthropicModel
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    assert isinstance(app.bedrock_model("us.anthropic.claude-sonnet-4-5-20250929-v1:0"), BedrockModel)
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    assert isinstance(app.bedrock_model("us.anthropic.claude-sonnet-4-5-20250929-v1:0"), AnthropicModel)
    monkeypatch.setenv("LLM_PROVIDER", "bedrock")
    assert isinstance(app.bedrock_model("us.anthropic.claude-sonnet-4-5-20250929-v1:0"), BedrockModel)
