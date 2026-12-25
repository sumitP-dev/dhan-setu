"""Comparing the name a user typed with the account holder's name at the bank.

Banks store names in many shapes: upper case, initials, titles, word order. The match is
on words. Titles are dropped and order is ignored. Words pair up when they're the same,
or when one is a single letter that starts the other ("A Verma" ~ "Asha Verma"). The
names match when every word of the shorter name pairs with a different word of the
longer one, with at least one full word in common and, if either name has more than one
word, at least two pairs. So "Asha" doesn't match "Asha Verma", but "Asha Verma" matches
"Asha Rani Verma" and "A R Verma" matches "Asha Rani Verma".
"""

import re

from app.common.enums import NameMatch

_TITLES = frozenset({"MR", "MRS", "MS", "MISS", "DR", "SHRI", "SRI", "SMT", "KUM", "KUMARI"})
_NON_LETTERS = re.compile(r"[^A-Z]+")
_MIN_PAIRS = 2


def name_words(name: str) -> list[str]:
    words = _NON_LETTERS.sub(" ", name.upper()).split()
    return [w for w in words if w not in _TITLES]


def _initial_of(a: str, b: str) -> bool:
    return (len(a) == 1 and b.startswith(a)) or (len(b) == 1 and a.startswith(b))


def compare_names(typed: str, registered: str) -> NameMatch | None:
    """EXACT, PARTIAL, or None when the names don't match."""
    a, b = name_words(typed), name_words(registered)
    if not a or not b:
        return None
    if sorted(a) == sorted(b):
        return NameMatch.EXACT
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    remaining = list(longer)
    unpaired: list[str] = []
    full = 0
    # Same words first, so an initial never takes a word a full word needed.
    for word in shorter:
        if len(word) > 1 and word in remaining:
            remaining.remove(word)
            full += 1
        else:
            unpaired.append(word)
    for word in unpaired:
        partner = next((w for w in remaining if _initial_of(word, w)), None)
        if partner is None:
            return None
        remaining.remove(partner)
    pairs = len(shorter)
    if full == 0 or (len(longer) > 1 and pairs < _MIN_PAIRS):
        return None
    return NameMatch.PARTIAL
