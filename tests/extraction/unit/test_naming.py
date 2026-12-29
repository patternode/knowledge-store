"""Which entity a name is, under each of the collection's rules."""

from __future__ import annotations

import pytest

from extraction_spec import spec
from knowledge_store.extraction.domain.naming import Naming
from knowledge_store.extraction.domain.rdf import Iris
from knowledge_store.kernel.synonyms import Synonyms

SAME = Synonyms({"equivalences": [{"class": "SpaceAgency", "term": "AN", "prefer": "Agency Nova"}]})


def test_the_default_keeps_every_way_of_writing_a_name_apart():
    assert Naming().slug("X", "The Launch Pads") == "the-launch-pads"
    assert Naming().stamp() == {}


def test_words_brings_them_together():
    n = Naming("words")
    assert n.slug("X", "The Launch Pads") == n.slug("X", "Launch pad") == "launch-pad"
    assert n.stamp() == {"names": "words"} and len(n.slug("X", "!!!")) == 12


def test_an_equivalence_applies_under_either_rule_and_to_the_root_class():
    for rule in ("exact", "words"):
        ids = Iris(spec(), Naming(rule, SAME))
        assert ids.entity("SpaceAgency", "AN") == ids.entity("SpaceAgency", "Agency Nova")
        assert ids.entity("Mission", "AN") != ids.entity("Mission", "Agency Nova")
    assert Naming("exact", SAME).stamp() == {"synonyms": SAME.fingerprint}


def test_an_unknown_rule_is_refused():
    with pytest.raises(ValueError, match="extraction.names"):
        Naming("fuzzy")
