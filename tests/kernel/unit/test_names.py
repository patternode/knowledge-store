"""Kernel: the words that make up a name."""

from __future__ import annotations

import pytest

from knowledge_store.kernel.names import identity_words, is_abbreviation


@pytest.mark.parametrize("a, b", [
    ("Launch Windows", "launch window"),
    ("Suppliers' guarantees", "Supplier Guarantees"),
    ("Needs & Objectives", "Needs and Objectives"),
    ("The Outer Space Act 2004", "Outer Space Act 2004"),
    ("Head of the region", "Head of region"),
    ("Service Level Agreements (SLAs)", "Service Level Agreement"),
    ("Return and Refund Policy (RRP)", "Return and Refund Policy"),
    ("Outer Space Act 1999 (OSA)", "Outer Space Act 1999"),
    ("Operations and Partnerships (O&P) team", "Operations & Partnerships team"),
    ("Service Level Agreement (SLA", "Service Level Agreement"),
])
def test_two_ways_to_write_one_name(a, b):
    assert identity_words(a) == identity_words(b)


@pytest.mark.parametrize("a, b", [
    ("Category A", "Category"),
    ("Service Level Agreement (XYZ)", "Service Level Agreement"),
    ("Term Contract (TC01)", "Term Contract"),
    ("Level 5 (Outdoor)", "Level 5"),
    ("Mission Alpha (2011)", "Mission Alpha"),
    ("Level Alpha (A)", "Level Alpha"),
    ("Cover (Net/Gross)", "Cover (Gross / Net)"),
    ("Site Pass", "Visitor Site Pass"),
    ("Level 3 Pass", "Pass Level 3"),
    ("SitePass", "Site Pass"),
])
def test_two_names_that_stay_different(a, b):
    assert identity_words(a) != identity_words(b)


def test_singulars():
    assert identity_words("Addresses Facilities Branches Boxes") == ["address", "facility", "branch", "box"]
    assert identity_words("Business Access Status Analysis gas") == ["business", "access", "status", "analysis", "gas"]


def test_a_name_that_is_only_a_bracket_keeps_its_word_and_one_with_no_words_has_none():
    assert identity_words("(SLA)") == ["sla"] and identity_words("!!!") == []


def test_an_abbreviation_is_the_initials_of_the_whole_name():
    assert is_abbreviation("SLA", "Service Level Agreement") and is_abbreviation("RB", "Return to Base")
    for short, name in (("SL", "Service Level Agreement"), ("Cancel", "Close"), ("S", "Service"), ("AB01", "Apron Bay 01")):
        assert not is_abbreviation(short, name)
