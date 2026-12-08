import uuid
from datetime import datetime
from enum import StrEnum
from typing import Literal, Self

from pydantic import Field, StrictInt, model_validator

from app.common.enums import CardNetwork, Currency, PaymentMethod, PaymentStatus, RefundStatus
from app.common.schemas import RequestModel, ResponseModel
from app.modules.payments.gateway.base import MIN_ORDER_AMOUNT_PAISE


class CheckoutOptions(ResponseModel):
    """Pass these to Razorpay checkout."""

    key_id: str
    order_id: str
    customer_id: str = Field(description="Empty for UPI payments (no saved cards to list).")
    method: Literal[PaymentMethod.CARD, PaymentMethod.UPI] = Field(
        description="Open checkout for this method only."
    )


class PaymentCreate(RequestModel):
    # StrictInt: 100.0 or "100" are refused, so amounts are never floats.
    amount_paise: StrictInt = Field(ge=MIN_ORDER_AMOUNT_PAISE, examples=[50000])
    method: Literal[PaymentMethod.CARD, PaymentMethod.UPI] = Field(
        default=PaymentMethod.CARD,
        description="card: pay with a saved card (card_id). upi: pay from any UPI app.",
    )
    card_id: uuid.UUID | None = Field(
        default=None,
        description="Card payments: a saved card (GET /cards). No other card is accepted.",
    )
    # No control characters (they'd end up in logs and statements).
    description: str | None = Field(
        default=None, min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f]+$"
    )

    @model_validator(mode="after")
    def _card_only_for_card_payments(self) -> Self:
        if self.method == PaymentMethod.CARD and self.card_id is None:
            msg = "card_id is required for card payments"
            raise ValueError(msg)
        if self.method == PaymentMethod.UPI and self.card_id is not None:
            msg = "card_id is only for card payments"
            raise ValueError(msg)
        return self


class PaymentVerify(RequestModel):
    """What Razorpay checkout returns (razorpay_payment_id, razorpay_signature)."""

    payment_id: str = Field(pattern=r"^pay_[A-Za-z0-9]{8,40}$")
    signature: str = Field(pattern=r"^[0-9a-f]{64}$")


class PaymentCard(ResponseModel):
    id: uuid.UUID
    last4: str
    network: CardNetwork


class PaymentRead(ResponseModel):
    id: uuid.UUID
    status: PaymentStatus = Field(
        description="pending = being processed: poll GET /payments/{id} until it changes."
    )
    amount_paise: int
    currency: Currency
    method: PaymentMethod
    description: str | None
    card: PaymentCard | None
    payer_vpa: str | None = Field(description="UPI payments: the UPI ID that paid, if known.")
    failure_code: str | None
    failure_message: str | None
    refund_status: RefundStatus | None
    created_at: datetime
    paid_at: datetime | None


class PaymentOrderCreated(ResponseModel):
    payment: PaymentRead
    checkout: CheckoutOptions


class HistoryStatus(StrEnum):
    """Filters for the payment history (payments never taken to checkout aren't listed)."""

    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    REFUNDED = "refunded"


class PaymentList(ResponseModel):
    items: list[PaymentRead]
    next_cursor: str | None = Field(
        description="Pass as `cursor` for the next page; null when there are no more."
    )
