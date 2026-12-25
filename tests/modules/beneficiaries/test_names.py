import pytest

from app.common.enums import NameMatch
from app.modules.beneficiaries.names import compare_names


@pytest.mark.parametrize(
    ("typed", "registered", "expected"),
    [
        ("Asha Verma", "ASHA VERMA", NameMatch.EXACT),
        ("Asha  Verma", "Verma Asha", NameMatch.EXACT),
        ("Mrs. Asha Verma", "ASHA VERMA", NameMatch.EXACT),
        ("Asha Verma", "A VERMA", NameMatch.PARTIAL),
        ("A Verma", "ASHA VERMA", NameMatch.PARTIAL),
        ("Asha Verma", "ASHA RANI VERMA", NameMatch.PARTIAL),
        ("A R Verma", "ASHA RANI VERMA", NameMatch.PARTIAL),
        ("Rahul", "RAHUL", NameMatch.EXACT),
        ("Asha Verma", "RAHUL KUMAR SHARMA", None),
        ("Asha", "ASHA VERMA", None),  # one word isn't enough when the bank has more
        ("A V", "ASHA VERMA", None),  # initials only: no full word in common
        ("Asha Sharma", "ASHA VERMA", None),
        ("Asha Verma", "", None),
        ("...", "ASHA VERMA", None),
    ],
)
def test_compare_names(typed: str, registered: str, expected: NameMatch | None) -> None:
    assert compare_names(typed, registered) == expected
