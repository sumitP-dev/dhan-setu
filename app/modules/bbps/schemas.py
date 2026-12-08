import uuid
from datetime import date, datetime
from typing import Annotated, Literal, Self

from pydantic import Field, StrictInt, StringConstraints, model_validator

from app.common.enums import BillCategory, BillPaymentStatus, PaymentMethod
from app.common.schemas import RequestModel, ResponseModel
from app.modules.bbps.provider.base import BILLER_ID_PATTERN
from app.modules.payments.schemas import CheckoutOptions, PaymentRead

ParamKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,31}$")]
# No control characters: account details end up in logs and in requests to billers.
ParamValue = Annotated[
    str, StringConstraints(min_length=1, max_length=64, pattern=r"^[^\x00-\x1f\x7f]+$")
]
BillParams = Annotated[
    dict[ParamKey, ParamValue],
    Field(
        min_length=1,
        max_length=5,
        description='The biller\'s `params`, by key, e.g. {"account_id": "1234567890"}.',
    ),
]


class CategoryRead(ResponseModel):
    id: BillCategory
    name: str
    biller_count: int


class BillerParamRead(ResponseModel):
    key: str
    label: str
    pattern: str = Field(description="A regular expression the whole value must match.")
    hint: str


class BillerRead(ResponseModel):
    id: str
    name: str
    category: BillCategory
    region: str | None
    params: list[BillerParamRead]
    fetch_supported: bool = Field(
        description="true: fetch the bill, then pay it. false: the biller sends no bill "
        "(e.g. a recharge); pay an amount between min_amount_paise and max_amount_paise."
    )
    min_amount_paise: int
    max_amount_paise: int


class BillerList(ResponseModel):
    items: list[BillerRead]


class BillFetchRequest(RequestModel):
    biller_id: str = Field(pattern=BILLER_ID_PATTERN)
    params: BillParams


class BillRead(ResponseModel):
    id: uuid.UUID = Field(description="Pass as bill_id to pay this bill.")
    biller_id: str
    biller_name: str
    category: BillCategory
    params: dict[str, str]
    customer_name: str | None
    bill_number: str | None
    bill_date: date | None
    due_date: date | None
    amount_paise: int
    expires_at: datetime = Field(description="Fetch the bill again to pay it after this.")


class BillPaymentCreate(RequestModel):
    """Either bill_id (a fetched bill), or biller_id + params + amount_paise (a biller that
    sends no bill, like a DTH recharge)."""

    method: Literal[PaymentMethod.CARD, PaymentMethod.UPI]
    card_id: uuid.UUID | None = Field(default=None, description="Card payments: a saved card.")
    bill_id: uuid.UUID | None = None
    biller_id: str | None = Field(default=None, pattern=BILLER_ID_PATTERN)
    params: BillParams | None = None
    amount_paise: StrictInt | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _one_way_to_say_what_to_pay(self) -> Self:
        if self.method == PaymentMethod.CARD and self.card_id is None:
            msg = "card_id is required for card payments"
            raise ValueError(msg)
        if self.method == PaymentMethod.UPI and self.card_id is not None:
            msg = "card_id is only for card payments"
            raise ValueError(msg)
        direct = (self.biller_id, self.params, self.amount_paise)
        if self.bill_id is not None:
            if any(value is not None for value in direct):
                msg = "send bill_id alone, or biller_id with params and amount_paise"
                raise ValueError(msg)
        elif any(value is None for value in direct):
            msg = "send bill_id, or biller_id with params and amount_paise"
            raise ValueError(msg)
        return self


class BillPaymentRead(ResponseModel):
    id: uuid.UUID
    status: BillPaymentStatus = Field(
        description="awaiting_payment: complete checkout. processing: paid, waiting for the "
        "biller; poll GET /bbps/payments/{id}. success: the biller has it (bbps_txn_ref). "
        "failed: see failure_message; any money taken is refunded (payment.refund_status)."
    )
    biller_id: str
    biller_name: str
    category: BillCategory
    params: dict[str, str]
    customer_name: str | None
    bill_number: str | None
    due_date: date | None
    amount_paise: int
    bbps_txn_ref: str | None = Field(description="Proof of payment the biller recognises.")
    failure_code: str | None
    failure_message: str | None
    created_at: datetime
    completed_at: datetime | None
    payment: PaymentRead = Field(description="The card or UPI payment that paid the bill.")


class BillPaymentCreated(ResponseModel):
    bill_payment: BillPaymentRead
    checkout: CheckoutOptions


class BillPaymentList(ResponseModel):
    items: list[BillPaymentRead]
    next_cursor: str | None = Field(
        description="Pass as `cursor` for the next page; null when there are no more."
    )
