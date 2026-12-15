"""Card numbers never get stored, even when a customer types one into a support chat."""

import re

# 13 to 19 digits, which may be grouped with single spaces or hyphens ("4111 1111 ...").
_CARD_LIKE = re.compile(r"(?<![\d])\d(?:[ -]?\d){12,18}(?![\d])")
MASKED_CARD = "[card number removed]"


def _luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:  # noqa: PLR2004
                value -= 9
        total += value
    return total % 10 == 0


def mask_card_numbers(text: str) -> str:
    """Replace anything that looks like a real card number (13-19 digits passing the
    Luhn check). Other long numbers, like a 12-digit UPI reference, stay as they are."""

    def replace(match: re.Match[str]) -> str:
        digits = re.sub(r"[ -]", "", match.group())
        return MASKED_CARD if _luhn_valid(digits) else match.group()

    return _CARD_LIKE.sub(replace, text)
