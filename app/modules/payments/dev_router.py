"""A stand-in for Razorpay's checkout screen, for local development only.

With PAYMENT_GATEWAY=fake no money moves and Razorpay's real checkout can't open (the
fake's key isn't a real account). When `fake_checkout_enabled` (fake gateway, DEBUG on,
not production), the app's development build shows its own sheet instead and reports
the chosen outcome here. This plays the user paying in checkout and returns what
checkout would hand the app (payment id + signature); the app then completes the
payment or card check through the normal endpoints, which verify it as usual.
app/main.py only mounts this router in that case.
"""

from enum import StrEnum
from typing import Annotated, Literal

from fastapi import APIRouter, Path
from pydantic import Field

from app.common.enums import CardNetwork, CardType
from app.common.exceptions import NotFoundError
from app.common.schemas import RequestModel, ResponseModel
from app.core.database import DbSession
from app.modules.cards.repository import CardRepository
from app.modules.payments.dependencies import PaymentGatewayDep
from app.modules.payments.gateway.base import (
    GatewayCard,
    GatewayCardToken,
    GatewayNotFoundError,
    GatewayPaymentStatus,
)
from app.modules.payments.gateway.fake import FakePaymentGateway
from app.modules.payments.repository import PaymentRepository

router = APIRouter(prefix="/payments/dev", tags=["payments (development)"])


class FakeTestCard(StrEnum):
    """Test cards the stand-in offers; each tests a different path."""

    VISA_CREDIT = "visa_credit"
    MASTERCARD_DEBIT = "mastercard_debit"
    RUPAY_DEBIT = "rupay_debit"
    AMEX_CREDIT = "amex_credit"
    PREPAID = "prepaid"  # refused: only credit and debit cards can be added
    EXPIRED = "expired"  # refused: the saved token's expiry is in the past


_CARDS: dict[FakeTestCard, GatewayCard] = {
    FakeTestCard.VISA_CREDIT: GatewayCard(
        "1111", CardNetwork.VISA, CardType.CREDIT, "HDFC Bank", 12, 2030
    ),
    FakeTestCard.MASTERCARD_DEBIT: GatewayCard(
        "4444", CardNetwork.MASTERCARD, CardType.DEBIT, "ICICI Bank", 8, 2029
    ),
    FakeTestCard.RUPAY_DEBIT: GatewayCard(
        "6070", CardNetwork.RUPAY, CardType.DEBIT, "State Bank of India", 3, 2031
    ),
    FakeTestCard.AMEX_CREDIT: GatewayCard(
        "0005", CardNetwork.AMEX, CardType.CREDIT, "American Express", 6, 2028
    ),
    FakeTestCard.PREPAID: GatewayCard(
        "9990", CardNetwork.VISA, CardType.PREPAID, "Axis Bank", 1, 2030
    ),
    FakeTestCard.EXPIRED: GatewayCard(
        "0002", CardNetwork.MASTERCARD, CardType.CREDIT, "Kotak Mahindra Bank", 1, 2020
    ),
}


class FakeCheckout(RequestModel):
    card: FakeTestCard = FakeTestCard.VISA_CREDIT
    declined: bool = Field(default=False, description="The bank declines the payment.")
    save_card: bool = Field(default=False, description="The 'Save card' box is ticked.")
    customer_id: str | None = Field(default=None, pattern=r"^cust_[A-Za-z0-9]{8,40}$")
    saved_card: Literal["chosen", "other"] | None = Field(
        default=None,
        description=(
            "For a payment: pay with the saved card the user picked, or with another of "
            "their saved cards (the server must refuse and refund that). `card` is ignored."
        ),
    )
    upi_vpa: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9._-]{2,64}@[A-Za-z]{2,32}$",
        description=(
            "Pay by UPI from this UPI ID instead of a card (`card`, `save_card` and "
            "`saved_card` are ignored)."
        ),
    )


class FakeCheckoutResult(ResponseModel):
    """What Razorpay checkout hands the app."""

    order_id: str
    payment_id: str
    signature: str


@router.post("/checkout/{order_id}", include_in_schema=False)
async def fake_checkout(
    order_id: Annotated[str, Path(pattern=r"^order_[A-Za-z0-9]{8,40}$")],
    body: FakeCheckout,
    gateway: PaymentGatewayDep,
    db: DbSession,
) -> FakeCheckoutResult:
    if not isinstance(gateway, FakePaymentGateway):
        raise NotFoundError("Not found")
    token_id = None
    if body.saved_card is not None and body.upi_vpa is None:
        token_id = await _saved_token(db, gateway, order_id, body.saved_card)
    try:
        result = gateway.complete_checkout(
            order_id,
            status=GatewayPaymentStatus.FAILED if body.declined else GatewayPaymentStatus.CAPTURED,
            card=_CARDS[body.card],
            customer_id=body.customer_id,
            save_card=body.save_card,
            token_id=token_id,
            upi_vpa=body.upi_vpa,
        )
    except GatewayNotFoundError:
        raise NotFoundError("Order not found", code="order_not_found") from None
    return FakeCheckoutResult(
        order_id=result.order_id, payment_id=result.payment_id, signature=result.signature
    )


async def _saved_token(
    db: DbSession, gateway: FakePaymentGateway, order_id: str, which: Literal["chosen", "other"]
) -> str:
    """The gateway token of the card picked for this payment, or of a different card of
    the same customer (made up if they have only one)."""
    payment = await PaymentRepository(db).get_by_order_id(order_id)
    card = (
        await CardRepository(db).get_by_id(payment.user_id, payment.card_id)
        if payment is not None and payment.card_id is not None
        else None
    )
    if card is None:
        raise NotFoundError("Order not found", code="order_not_found")
    if card.gateway_token_id not in gateway.tokens:
        # The fake keeps tokens in memory, so a restart (e.g. --reload) forgets them while
        # the card stays in the database. Put it back as it was saved.
        gateway.tokens[card.gateway_token_id] = GatewayCardToken(
            id=card.gateway_token_id,
            customer_id=card.gateway_customer_id,
            card=GatewayCard(
                last4=card.last4,
                network=card.network,
                card_type=card.card_type,
                issuer=card.issuer,
                expiry_month=card.expiry_month,
                expiry_year=card.expiry_year,
            ),
        )
    if which == "chosen":
        return card.gateway_token_id
    for token in gateway.tokens.values():
        if token.customer_id == card.gateway_customer_id and token.id != card.gateway_token_id:
            return token.id
    other = GatewayCardToken(
        id=f"token_Other{card.id.hex[:12]}",
        customer_id=card.gateway_customer_id,
        card=_CARDS[FakeTestCard.MASTERCARD_DEBIT],
    )
    gateway.tokens[other.id] = other
    return other.id
