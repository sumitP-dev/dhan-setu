import uuid
from datetime import date, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.common.enums import BillCategory, BillPaymentStatus
from app.core.database import Base, TimestampMixin, UTCDateTime, UUIDPrimaryKeyMixin, str_enum


class BillFetch(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A bill as the biller sent it. Paying it quotes this row, so the amount comes from
    the biller, never from the app."""

    __tablename__ = "bill_fetches"
    __table_args__ = (
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        Index("ix_bill_fetches_user_created", "user_id", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    biller_id: Mapped[str] = mapped_column(String(20))
    biller_name: Mapped[str] = mapped_column(String(100))
    category: Mapped[BillCategory] = mapped_column(str_enum(BillCategory, length=24))
    # The account details the user entered, e.g. {"account_id": "1234567890"}.
    params: Mapped[dict[str, str]] = mapped_column(JSON)
    customer_name: Mapped[str | None] = mapped_column(String(100))
    bill_number: Mapped[str | None] = mapped_column(String(50))
    bill_date: Mapped[date | None] = mapped_column(Date)
    due_date: Mapped[date | None] = mapped_column(Date)
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    provider_reference: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)

    def __repr__(self) -> str:
        return f"BillFetch(id={self.id!s}, biller_id={self.biller_id})"


class BillPayment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Paying a bill: the user pays us (a card or UPI payment), then we pay the biller.
    The biller is only paid once that payment has succeeded."""

    __tablename__ = "bill_payments"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "idempotency_key", name="uq_bill_payments_user_idempotency_key"
        ),
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        Index("ix_bill_payments_user_created", "user_id", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    idempotency_key: Mapped[str] = mapped_column(String(64))
    request_hash: Mapped[str] = mapped_column(String(64))
    payment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("payments.id", ondelete="RESTRICT"), unique=True
    )
    # The fetched bill being paid; null for billers that send no bill (recharges).
    bill_fetch_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bill_fetches.id", ondelete="RESTRICT"), index=True
    )
    biller_id: Mapped[str] = mapped_column(String(20))
    biller_name: Mapped[str] = mapped_column(String(100))
    category: Mapped[BillCategory] = mapped_column(str_enum(BillCategory, length=24))
    params: Mapped[dict[str, str]] = mapped_column(JSON)
    customer_name: Mapped[str | None] = mapped_column(String(100))
    bill_number: Mapped[str | None] = mapped_column(String(50))
    due_date: Mapped[date | None] = mapped_column(Date)
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[BillPaymentStatus] = mapped_column(
        str_enum(BillPaymentStatus, length=24),
        default=BillPaymentStatus.AWAITING_PAYMENT,
        server_default="awaiting_payment",
    )
    failure_code: Mapped[str | None] = mapped_column(String(64))
    # The BBPS transaction reference, once the biller has accepted the payment.
    bbps_txn_ref: Mapped[str | None] = mapped_column(String(64), unique=True)
    sent_to_biller_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    def __repr__(self) -> str:
        return f"BillPayment(id={self.id!s}, status={self.status!s})"
