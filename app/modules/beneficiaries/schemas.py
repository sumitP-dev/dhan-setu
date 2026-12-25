import uuid
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BeforeValidator, Field, StrictInt, model_validator

from app.common.enums import BankVerificationStatus, NameMatch, PaymentMethod, TransferStatus
from app.common.schemas import RequestModel, ResponseModel
from app.modules.beneficiaries.ifsc import IFSC_PATTERN
from app.modules.payments.schemas import CheckoutOptions, PaymentRead


def _collapse_spaces(value: object) -> object:
    return " ".join(value.split()) if isinstance(value, str) else value


def _upper(value: object) -> object:
    return value.strip().upper() if isinstance(value, str) else value


# Letters with spaces, dots, apostrophes and hyphens: how names appear on bank accounts.
PersonName = Annotated[
    str,
    BeforeValidator(_collapse_spaces),
    Field(min_length=2, max_length=100, pattern=r"^[A-Za-z][A-Za-z .'-]*$"),
]
# Indian bank account numbers are 9 to 18 digits.
AccountNumber = Annotated[str, Field(pattern=r"^[0-9]{9,18}$")]
Ifsc = Annotated[str, BeforeValidator(_upper), Field(pattern=IFSC_PATTERN)]


def _blank_to_none(value: str | None) -> str | None:
    return value or None


Nickname = Annotated[
    str | None,
    BeforeValidator(_collapse_spaces),
    Field(default=None, max_length=40),
    AfterValidator(_blank_to_none),
]


class IfscRead(ResponseModel):
    ifsc: str
    bank_name: str
    bank_code: str
    branch: str
    city: str | None
    state: str | None
    address: str | None
    imps: bool
    neft: bool


class BankVerificationCreate(RequestModel):
    name: PersonName = Field(description="The account holder's name, as on the account.")
    account_number: AccountNumber
    ifsc: Ifsc


class BankVerificationRead(ResponseModel):
    id: uuid.UUID
    status: BankVerificationStatus
    failure_code: str | None
    failure_message: str | None
    name: str
    registered_name: str | None = Field(
        description="The bank's name for the account holder. Only when the names match."
    )
    name_match: NameMatch | None
    ifsc: str
    bank_name: str
    branch: str
    account_last4: str
    expires_at: datetime = Field(description="A passed check can be saved until then.")
    created_at: datetime


class BeneficiaryCreate(RequestModel):
    verification_id: uuid.UUID = Field(description="A passed check from /verifications.")
    nickname: Nickname = None


class BeneficiaryRead(ResponseModel):
    id: uuid.UUID
    name: str
    nickname: str | None
    registered_name: str
    name_match: NameMatch
    ifsc: str
    bank_name: str
    branch: str
    account_last4: str
    created_at: datetime


# What banks accept in a transfer's remark: letters, digits, spaces and a little
# punctuation.
TransferNote = Annotated[
    str | None,
    BeforeValidator(_collapse_spaces),
    Field(default=None, max_length=50, pattern=r"^[A-Za-z0-9 .,/-]*$"),
    AfterValidator(_blank_to_none),
]


class TransferCreate(RequestModel):
    beneficiary_id: uuid.UUID
    amount_paise: StrictInt = Field(gt=0, description="In paise (₹1 = 100).")
    method: Literal[PaymentMethod.CARD, PaymentMethod.UPI]
    card_id: uuid.UUID | None = Field(default=None, description="Card payments: a saved card.")
    note: TransferNote = Field(
        default=None, description="Shown on the beneficiary's bank statement."
    )

    @model_validator(mode="after")
    def _card_only_for_cards(self) -> Self:
        if self.method == PaymentMethod.CARD and self.card_id is None:
            msg = "card_id is required for card payments"
            raise ValueError(msg)
        if self.method == PaymentMethod.UPI and self.card_id is not None:
            msg = "card_id is only for card payments"
            raise ValueError(msg)
        return self


class TransferRead(ResponseModel):
    id: uuid.UUID
    status: TransferStatus = Field(
        description="awaiting_payment: complete checkout. processing: paid, waiting for the "
        "bank; poll GET /transfers/{id}. success: the account was credited (utr). failed: "
        "see failure_message; any money taken is refunded (payment.refund_status)."
    )
    beneficiary_id: uuid.UUID
    beneficiary_name: str
    bank_name: str
    ifsc: str
    account_last4: str
    amount_paise: int
    note: str | None
    utr: str | None = Field(description="The bank's reference for the credit.")
    failure_code: str | None
    failure_message: str | None
    created_at: datetime
    completed_at: datetime | None
    payment: PaymentRead = Field(description="The card or UPI payment that paid for it.")


class TransferCreated(ResponseModel):
    transfer: TransferRead
    checkout: CheckoutOptions


class TransferList(ResponseModel):
    items: list[TransferRead]
    next_cursor: str | None = Field(
        description="Pass as `cursor` for the next page; null when there are no more."
    )
