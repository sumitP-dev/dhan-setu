import pytest

from app.modules.support.masking import MASKED_CARD, mask_card_numbers


@pytest.mark.parametrize(
    "text",
    [
        "my card 4111111111111111 was charged",
        "my card 4111 1111 1111 1111 was charged",
        "my card 4111-1111-1111-1111 was charged",
        "amex 378282246310005 please check",
        "rupay 6522 1100 0000 0003 failed",
    ],
)
def test_masks_card_numbers(text: str) -> None:
    masked = mask_card_numbers(text)
    assert MASKED_CARD in masked
    assert "1111 1111" not in masked
    assert not any(run in masked for run in ("4111111111111111", "378282246310005"))


@pytest.mark.parametrize(
    "text",
    [
        "UPI ref 412345678901 not credited",  # 12 digits: too short for a card
        "call me on 9876543210",
        "order 4111111111111112 failed",  # 16 digits, but not a valid card number
        "amount 1,500 on 15/12/2026",
    ],
)
def test_keeps_other_numbers(text: str) -> None:
    assert mask_card_numbers(text) == text


def test_masks_every_card_in_a_message() -> None:
    masked = mask_card_numbers("4111111111111111 and 5555555555554444")
    assert masked == f"{MASKED_CARD} and {MASKED_CARD}"
