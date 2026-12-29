"""Which passages to link to which entities by name."""

from __future__ import annotations

from knowledge_store.extraction.domain.links import plan_links


def entity(i, *names, cited=()):
    return {"id": i, "links": 1, "names": [n if isinstance(n, tuple) else (n, True) for n in names], "cited": list(cited)}


def passage(i, text, seq=0, scope="public"):
    return {"id": i, "doc": "d", "seq": seq, "scope": scope, "text": text}


def links(entities, passages, cited=(), max_passages=10, per_entity=5):
    out = plan_links(entities, passages, set(cited), max_passages=max_passages, per_entity=per_entity)
    return out, {e: [i["id"] for i in items] for e, items in out["links"].items()}


def test_a_passage_the_entity_already_cites_is_not_linked():
    _, got = links([entity("x", "Permit", cited=["p1"])], [passage("p1", "Permit."), passage("p2", "A permit.")], ["p1"])
    assert got == {"x": ["p2"]}
    assert links([entity("x", "Permit", cited=["p1"])], [passage("p1", "Permit.")], ["p1"])[1] == {}


def test_a_passage_no_fact_cites_comes_first_then_the_one_that_names_it_most():
    out, got = links([entity("x", "Permit")], [passage("cited", "Permit permit permit"), passage("once", "Permit", 1),
                                               passage("twice", "Permit, permit", 2)], ["cited"])
    assert got == {"x": ["twice", "once", "cited"]} and out["uncited"] == 2 and out["passages"] == 3


def test_each_entity_keeps_its_best_few_and_as_many_public_ones():
    ps = [passage("a", "Permit permit permit", 0, "private"), passage("b", "Permit permit", 1, "private"), passage("c", "Permit", 2)]
    assert links([entity("x", "Permit")], ps, per_entity=1)[1] == {"x": ["a", "c"]}
    assert links([entity("x", "Permit")], ps, per_entity=0)[1] == {}


def test_an_entity_named_almost_everywhere_is_left_out():
    ps = [passage(f"p{i}", "The visitor asked.", i) for i in range(5)] + [passage("x", "Permit", 9)]
    out, got = links([entity("v", "Visitor"), entity("x", "Permit")], ps, max_passages=4)
    assert set(got) == {"x"} and out["generic"] == 1


def test_a_private_name_is_not_matched_in_a_public_passage():
    _, got = links([entity("n", "Agency Nova", ("Hush Agency", False))],
                   [passage("pub", "Hush Agency"), passage("priv", "Hush Agency", 1, "private")])
    assert got == {"n": ["priv"]}
