"""Kernel: which names a text holds, as whole words."""

from __future__ import annotations

from knowledge_store.kernel.mentions import Names, keep_best, named_in, tokens


def names_of(*rows):
    return Names([(i, links, [(n, True) if isinstance(n, str) else n for n in ns]) for i, links, ns in rows])


def found(names, text, **kw):
    return dict(named_in(names, tokens(text), **kw))


def test_a_name_is_found_as_whole_words_ignoring_case_and_punctuation():
    assert found(names_of(("x", 1, ["Launch pad"])), "The LAUNCH-pad was cleared.") == {"x": 1}
    assert found(names_of(("x", 1, ["Block"])), "Blocked roads and blockage") == {}


def test_a_name_with_no_word_of_three_letters_is_not_a_name():
    assert found(names_of(("x", 1, ["QA", "of it"])), "Ask QA of it.") == {}


def test_how_often_an_entity_is_named_is_counted_over_all_its_names():
    names = names_of(("x", 1, ["Site Access Permit", "SAP"]))
    assert found(names, "Ask for a SAP. The SAP lasts a day. Site Access Permit.") == {"x": 3}


def test_a_name_inside_a_longer_one_is_kept_only_when_better_connected():
    names = names_of(("long", 2, ["Level 5 permit"]), ("hub", 5, ["Level 5"]), ("tiny", 1, ["Permit"]))
    assert found(names, "A Level 5 permit holder") == {"long": 1, "hub": 1}


def test_a_public_text_counts_only_the_names_a_public_caller_may_know():
    names = names_of(("n", 1, ["Agency Nova", ("Hush Agency", False)]))
    assert found(names, "The Hush Agency launched it.") == {"n": 1}
    assert found(names, "The Hush Agency launched it.", public_only=True) == {}


def test_keep_best_returns_payloads_longest_and_best_connected_first():
    rows = [(1, 1, "permit", "c", "C"), (3, 1, "level 5 permit", "a", "A"), (2, 5, "level 5", "b", "B")]
    assert keep_best(rows) == ["A", "B"]
