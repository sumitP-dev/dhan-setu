import uuid
from datetime import date, datetime

from app.common.enums import (
    BeneficiaryStatus,
    BillCategory,
    BillPaymentStatus,
    CardNetwork,
    CardStatus,
    CardType,
    Currency,
    KycStatus,
    NameMatch,
    PaymentMethod,
    PaymentStatus,
    RefundStatus,
    TransferStatus,
    UserRole,
    UserStatus,
)
from app.common.schemas import ResponseModel


class Page[T](ResponseModel):
    items: list[T]
    total: int
    limit: int
    offset: int


# ---- Users


class AdminUserItem(ResponseModel):
    id: uuid.UUID
    full_name: str
    email: str
    phone: str
    role: UserRole
    status: UserStatus
    kyc_status: KycStatus
    active_cards: int
    created_at: datetime
    last_login_at: datetime | None


class AdminKycSummary(ResponseModel):
    status: KycStatus
    submitted_at: datetime | None
    decided_at: datetime | None
    decided_by: str | None  # the admin's name
    # Set when the latest decision was a rejection.
    rejection_reason: str | None
    rejection_note: str | None


class AdminCardRead(ResponseModel):
    """A saved card. Only what is safe to show: never the gateway token."""

    id: uuid.UUID
    last4: str
    network: CardNetwork
    card_type: CardType
    issuer: str | None
    expiry_month: int
    expiry_year: int
    expired: bool
    is_default: bool
    status: CardStatus
    created_at: datetime
    removed_at: datetime | None


class AdminUserDetail(AdminUserItem):
    kyc: AdminKycSummary
    cards: list[AdminCardRead]  # active first, then removed; newest first within each


# ---- Cards


class AdminCardOwner(ResponseModel):
    id: uuid.UUID
    full_name: str
    phone: str
    kyc_status: KycStatus


class AdminCardItem(AdminCardRead):
    owner: AdminCardOwner


# ---- Payments


class AdminPaymentCard(ResponseModel):
    id: uuid.UUID
    last4: str
    network: CardNetwork
    card_type: CardType
    issuer: str | None


class AdminPaymentItem(ResponseModel):
    id: uuid.UUID
    status: PaymentStatus
    amount_paise: int
    currency: Currency
    method: PaymentMethod
    description: str | None
    card: AdminPaymentCard | None
    payer_vpa: str | None  # UPI payments: the UPI ID that paid, if known
    failure_code: str | None
    failure_message: str | None
    refund_status: RefundStatus | None
    # For finding the payment in the gateway's dashboard.
    gateway_order_id: str
    gateway_payment_id: str | None
    created_at: datetime
    paid_at: datetime | None
    owner: AdminCardOwner
    bill_payment_id: uuid.UUID | None  # set when the payment paid a bill
    transfer_id: uuid.UUID | None  # set when the payment paid a bank transfer


class AdminPaymentEvent(ResponseModel):
    from_status: PaymentStatus | None
    to_status: PaymentStatus
    reason: str
    gateway_payment_id: str | None
    created_at: datetime


class AdminPaymentDetail(AdminPaymentItem):
    gateway_refund_id: str | None
    updated_at: datetime
    events: list[AdminPaymentEvent]  # oldest first


# ---- Bill payments


class AdminBillPaymentPayment(ResponseModel):
    """The card or UPI payment the user made for a bill or a bank transfer."""

    id: uuid.UUID
    status: PaymentStatus
    method: PaymentMethod
    card: AdminPaymentCard | None
    payer_vpa: str | None
    failure_code: str | None
    refund_status: RefundStatus | None
    gateway_order_id: str
    gateway_payment_id: str | None
    gateway_refund_id: str | None
    paid_at: datetime | None


class AdminBillPaymentItem(ResponseModel):
    id: uuid.UUID
    status: BillPaymentStatus
    biller_id: str
    biller_name: str
    category: BillCategory
    # The account details the user entered, e.g. {"account_id": "1234567890"}.
    params: dict[str, str]
    customer_name: str | None
    bill_number: str | None
    due_date: date | None
    amount_paise: int
    bbps_txn_ref: str | None
    failure_code: str | None
    failure_message: str | None  # as the user was told
    # Still waiting for the biller, or refused with the money not yet given back.
    needs_attention: bool
    created_at: datetime
    completed_at: datetime | None
    payment: AdminBillPaymentPayment
    owner: AdminCardOwner


class AdminFetchedBill(ResponseModel):
    """The bill as the biller sent it, before it was paid."""

    id: uuid.UUID
    customer_name: str | None
    bill_number: str | None
    bill_date: date | None
    due_date: date | None
    amount_paise: int
    provider_reference: str
    fetched_at: datetime
    expires_at: datetime


class AdminBillPaymentDetail(AdminBillPaymentItem):
    sent_to_biller_at: datetime | None
    updated_at: datetime
    # Null for billers that send no bill (recharges).
    fetched_bill: AdminFetchedBill | None
    # Whether "Check now" can change anything: not final yet.
    can_recheck: bool


# ---- Beneficiaries and bank transfers


class AdminBeneficiaryRead(ResponseModel):
    """A saved bank account. Only the last 4 digits: never the account number."""

    id: uuid.UUID
    name: str  # as the user typed it
    nickname: str | None
    registered_name: str  # as the bank has it
    name_match: NameMatch
    ifsc: str
    bank_name: str
    branch: str
    account_last4: str
    status: BeneficiaryStatus
    created_at: datetime
    removed_at: datetime | None


class AdminBeneficiaryItem(AdminBeneficiaryRead):
    transfers: int  # how many transfers were started to it, whatever happened to them
    owner: AdminCardOwner


class AdminTransferItem(ResponseModel):
    id: uuid.UUID
    status: TransferStatus
    beneficiary_id: uuid.UUID
    # Copied when the transfer was made, so they stay as they were.
    beneficiary_name: str
    bank_name: str
    ifsc: str
    account_last4: str
    amount_paise: int
    note: str | None
    utr: str | None  # the bank's reference, once the money arrived
    failure_code: str | None
    failure_message: str | None  # as the user was told
    # Paid but not taken further, waiting for the bank, or refused by the bank with the
    # money not yet given back.
    needs_attention: bool
    created_at: datetime
    completed_at: datetime | None
    payment: AdminBillPaymentPayment
    owner: AdminCardOwner


class AdminTransferDetail(AdminTransferItem):
    sent_at: datetime | None  # when the payout was sent to the bank
    updated_at: datetime
    beneficiary: AdminBeneficiaryRead  # as it is now (it may have been removed since)
    # Whether "Check now" can change anything: not final yet, or a refund to finish.
    can_recheck: bool
