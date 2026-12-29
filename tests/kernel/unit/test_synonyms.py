"""Kernel: other names for the same thing, to search with and to decide what is one entity."""

from __future__ import annotations

import pytest

from knowledge_store.kernel.synonyms import Synonyms

DATA = {"expansions": {"SLA": ["Service Level Agreement", "Service terms"], "Cancel": ["Close"]},
        "equivalences": [{"class": "Contract", "term": "SLA", "prefer": "Service Level Agreement"}]}


def test_a_term_brings_its_other_names_as_whole_words_in_any_form():
    s = Synonyms(DATA)
    assert s.expand("Who signs the slas?") == ["Service Level Agreement", "Service terms"]
    assert s.expand("cancel the SLA, then cancel it") == ["Service Level Agreement", "Service terms", "Close"]
    assert s.expand("a slat") == []
    assert Synonyms({"expansions": {"SLA": ["sla", "Terms"]}}).expand("SLA") == ["Terms"]


def test_only_an_abbreviation_works_in_reverse():
    s = Synonyms(DATA)
    assert s.expand("a service level agreement") == ["SLA"] and s.expand("Close it") == []


def test_an_abbreviation_is_precise_and_any_other_synonym_is_loose():
    s = Synonyms(DATA)
    assert s.precise("Who signs the SLA?") == ["Service Level Agreement"]
    assert s.loose("Who signs the SLA?") == [("Service terms", "Who signs the Service terms?")]


def test_a_query_is_written_again_with_each_other_name():
    s = Synonyms({"expansions": {"SLA": ["Terms"]}})
    assert s.queries("an SLA") == ["an Terms"] and s.queries("the slas") == ["the slas Terms"]


def test_an_equivalence_holds_only_in_its_class_and_for_whole_names():
    s = Synonyms(DATA)
    assert s.canonical("Contract", "sla") == "Service Level Agreement"
    assert s.canonical("Team", "SLA") == "SLA" and s.canonical("Contract", "SLA owner") == "SLA owner"


def test_the_fingerprint_follows_the_content():
    a, b = Synonyms(DATA), Synonyms(dict(DATA))
    assert a == b and hash(a) == hash(b) and a.fingerprint != Synonyms({}).fingerprint


@pytest.mark.parametrize("bad", [[], {"expansions": {"SLA": "Terms"}}, {"equivalences": [{"term": "SLA"}]}])
def test_a_list_in_another_form_is_refused(bad):
    with pytest.raises(ValueError, match="synonyms list"):
        Synonyms(bad)
