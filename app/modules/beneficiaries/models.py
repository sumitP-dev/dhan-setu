import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.common.enums import (
    BankVerificationStatus,
    BeneficiaryStatus,
    NameMatch,
    TransferStatus,
)
from app.core.database import Base, TimestampMixin, UTCDateTime, UUIDPrimaryKeyMixin, str_enum

_ACTIVE = text("status = 'active'")


class BankAccountVerification(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One check of a bank account with the bank, passed or failed. Failed checks are
    kept too: they count towards the daily limit, since each one costs money.

    The account number is encrypted (bound to this row); only its last 4 digits are
    stored in the clear. A passed check can be saved as a beneficiary once, for a while.
    """

    __tablename__ = "bank_account_verifications"
    __table_args__ = (
        CheckConstraint("length(account_last4) = 4", name="account_last4_length"),
        Index("ix_bank_account_verifications_user_created", "user_id", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(100))  # as the user typed it
    ifsc: Mapped[str] = mapped_column(String(11))
    bank_name: Mapped[str] = mapped_column(String(100))
    branch: Mapped[str] = mapped_column(String(100))
    account_number_encrypted: Mapped[str] = mapped_column(Text)
    account_last4: Mapped[str] = mapped_column(String(4))
    # Keyed hash of bank code + account number: finds the same account saved twice.
    account_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[BankVerificationStatus] = mapped_column(
        str_enum(BankVerificationStatus, length=16)
    )
    failure_code: Mapped[str | None] = mapped_column(String(64))
    # The bank's name for the account holder; only kept when the names matched.
    registered_name: Mapped[str | None] = mapped_column(String(100))
    name_match: Mapped[NameMatch | None] = mapped_column(str_enum(NameMatch, length=16))
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    # Set when this check was saved as a beneficiary; it can't be used again.
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    def __repr__(self) -> str:
        return f"BankAccountVerification(id={self.id!s}, status={self.status!s})"


class Beneficiary(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A bank account the user pays, saved after a passed check. Removing one keeps the
    row (status removed) for the payments made to it."""

    __tablename__ = "beneficiaries"
    __table_args__ = (
        CheckConstraint("length(account_last4) = 4", name="account_last4_length"),
        # An account can be saved once per user (among the ones not removed).
        Index(
            "uq_beneficiaries_user_account_active",
            "user_id",
            "account_hash",
            unique=True,
            postgresql_where=_ACTIVE,
            sqlite_where=_ACTIVE,
        ),
        Index("ix_beneficiaries_user_created", "user_id", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    verification_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bank_account_verifications.id", ondelete="RESTRICT"), unique=True
    )
    name: Mapped[str] = mapped_column(String(100))
    nickname: Mapped[str | None] = mapped_column(String(40))
    registered_name: Mapped[str] = mapped_column(String(100))
    name_match: Mapped[NameMatch] = mapped_column(str_enum(NameMatch, length=16))
    ifsc: Mapped[str] = mapped_column(String(11))
    bank_name: Mapped[str] = mapped_column(String(100))
    branch: Mapped[str] = mapped_column(String(100))
    account_number_encrypted: Mapped[str] = mapped_column(Text)
    account_last4: Mapped[str] = mapped_column(String(4))
    account_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[BeneficiaryStatus] = mapped_column(
        str_enum(BeneficiaryStatus, length=16),
        default=BeneficiaryStatus.ACTIVE,
        server_default="active",
    )
    removed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    def __repr__(self) -> str:
        return f"Beneficiary(id={self.id!s}, status={self.status!s})"


class BeneficiaryTransfer(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Paying a beneficiary: the user pays us (a card or UPI payment), then we pay the
    beneficiary's bank account. The bank account is only paid once that payment has
    succeeded. The beneficiary's details are copied here, so the record stays as it was
    even if the beneficiary is removed later."""

    __tablename__ = "beneficiary_transfers"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "idempotency_key", name="uq_beneficiary_transfers_user_idempotency_key"
        ),
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        Index("ix_beneficiary_transfers_user_created", "user_id", "created_at"),
        Index("ix_beneficiary_transfers_beneficiary_created", "beneficiary_id", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    idempotency_key: Mapped[str] = mapped_column(String(64))
    request_hash: Mapped[str] = mapped_column(String(64))
    payment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("payments.id", ondelete="RESTRICT"), unique=True
    )
    beneficiary_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("beneficiaries.id", ondelete="RESTRICT")
    )
    beneficiary_name: Mapped[str] = mapped_column(String(100))
    bank_name: Mapped[str] = mapped_column(String(100))
    ifsc: Mapped[str] = mapped_column(String(11))
    account_last4: Mapped[str] = mapped_column(String(4))
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    # Sent to the beneficiary's bank with the transfer (shows on their statement).
    note: Mapped[str | None] = mapped_column(String(50))
    status: Mapped[TransferStatus] = mapped_column(
        str_enum(TransferStatus, length=24),
        default=TransferStatus.AWAITING_PAYMENT,
        server_default="awaiting_payment",
    )
    failure_code: Mapped[str | None] = mapped_column(String(64))
    # The bank's reference (UTR) once the payout is confirmed.
    utr: Mapped[str | None] = mapped_column(String(32), unique=True)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    def __repr__(self) -> str:
        return f"BeneficiaryTransfer(id={self.id!s}, status={self.status!s})"
