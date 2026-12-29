"""The words that make up an entity's identity.

An entity is one node however a document writes its name, so a name is reduced to the words that
matter. The rules are limited to what is obvious from one name: case, apostrophes, plurals, "&"
as "and", the articles "the", "a" and "an", and a bracket that obviously abbreviates the words
before it. Anything that needs to know what a name means (word order, spacing, a code, a
qualifier, an abbreviation with no bracket) is left to the extraction step.

Node identity (when a collection asks for it) and the matching of synonyms use the same function, so a
plural or an ampersand in a text still finds the name.
"""

from __future__ import annotations

import re

_SMALL_WORDS = {"a", "an", "and", "for", "in", "of", "on", "or", "the", "to"}  # skipped when taking initials
_ARTICLES = {"a", "an", "the"}


def _initials(words_before: str) -> str:
    words = [w for w in re.findall(r"[a-z0-9]+", words_before.lower()) if w not in _SMALL_WORDS]
    while words and words[-1].isdigit():  # a year or number just before the bracket
        words.pop()
    return "".join(w[0] for w in words)


def _abbreviates(bracket: str, words_before: str) -> bool:
    """Whether the bracket is letters only and equals the initials of the words just before it, taken
    from the end of them. A plural "s" is allowed. "(SLA)" after "Service Level Agreement" does; a
    code like "(AB01)" and a qualifier like "(Outdoor)" do not, so they stay part of the name."""
    raw = bracket.strip()
    if not re.fullmatch(r"[A-Za-z&. ]+", raw):
        return False
    letters = re.sub(r"[^a-z]", "", raw.lower())
    initials = _initials(words_before)
    forms = {letters, letters[:-1]} if letters.endswith("s") else {letters}
    return any(len(f) >= 2 and initials.endswith(f) for f in forms)


def is_abbreviation(short: str, name: str) -> bool:
    """Whether short (letters only, at least two) is exactly the initials of name, as SLA is of Service Level Agreement."""
    letters = re.sub(r"[^a-z]", "", short.lower())
    return len(letters) >= 2 and bool(re.fullmatch(r"[A-Za-z&. ]+", short.strip())) and _initials(name) == letters


def _drop_abbreviations(name: str) -> str:
    def drop(m: re.Match) -> str:
        return " " if _abbreviates(m.group(1), name[:m.start()]) else m.group(0)
    return re.sub(r"\(([^)]*)(?:\)|$)", drop, name)  # a name cut off inside its bracket still ends in one


def _singular(word: str) -> str:
    if len(word) <= 3:
        return word
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith(("sses", "xes", "ches", "shes", "zes")):
        return word[:-2]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def identity_words(name: str) -> list[str]:
    """The singular lower-case words of a name that decide which entity it is."""
    kept = _drop_abbreviations(name).replace("&", " and ").replace("'", "").replace("\u2019", "")
    words = re.sub(r"[^0-9a-z]+", " ", kept.lower()).split()
    last = len(words) - 1
    return [_singular(w) for i, w in enumerate(words) if not (w in _ARTICLES and i < last)]
