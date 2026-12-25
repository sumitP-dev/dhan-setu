"""Paying a beneficiary ("transfers").

1. create_transfer: an ordinary card or UPI payment (one gateway order) for the amount,
   tied to the beneficiary. The app opens checkout as for any payment. Limits are checked
   first: a daily total, and less for a beneficiary added in the last day.
2. verify_transfer / get_transfer / payment webhooks / the background sweep: once that
   payment has succeeded, the beneficiary's bank account is paid through the payout
   provider, quoting our own reference so asking twice never pays twice. If the bank
   refuses, the user is refunded.

Locks are always taken payment first, then transfer, like the payment's own verify,
polling and webhook paths (and bill payments).
"""

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.common.enums import PaymentMethod, PaymentStatus, TransferStatus
from app.common.exceptions import ConflictError, InvalidInputError, NotFoundError
from app.core.config import Settings
from app.core.database import utcnow
from app.core.encryption import FieldCipher
from app.modules.bbps.service import format_rupees
from app.modules.beneficiaries.models import BeneficiaryTransfer
from app.modules.beneficiaries.payout import PayoutProvider
from app.modules.beneficiaries.payout.base import (
    PayoutOutcome,
    PayoutProviderError,
    PayoutRequest,
    PayoutState,
)
from app.modules.beneficiaries.service import (
    BeneficiariesUnavailableError,
    BeneficiaryNotFoundError,
    decrypt_account_number,
)
from app.modules.beneficiaries.transfer_repository import TransferRepository
from app.modules.payments.cursor import decode_cursor, encode_cursor
from app.modules.payments.models import Payment
from app.modules.payments.repository import PaymentRepository
from app.modules.payments.service import NewPayment, PaymentResult, PaymentService
from app.modules.users.models import User

logger = logging.getLogger(__name__)

MIN_TRANSFER_PAISE = 100  # ₹1

TRANSFER_FAILURE_MESSAGES = {
    "payment_failed": "The payment didn't go through. No money was taken.",
    "bank_rejected": (
        "The beneficiary's bank didn't accept this transfer. Your money is being refunded."
    ),
}


class TransferNotFoundError(NotFoundError):
    code = "transfer_not_found"
    message = "Transfer not found."


@dataclass(frozen=True, slots=True)
class NewTransfer:
    beneficiary_id: uuid.UUID
    amount_paise: int
    method: PaymentMethod
    card_id: uuid.UUID | None
    note: str | None

    def request_hash(self) -> str:
        fields = {
            "beneficiary_id": str(self.beneficiary_id),
            "amount_paise": self.amount_paise,
            "method": str(self.method),
            "card_id": str(self.card_id) if self.card_id else None,
            "note": self.note,
        }
        canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class TransferResult:
    transfer: BeneficiaryTransfer
    payment: PaymentResult


@dataclass(frozen=True, slots=True)
class TransferPage:
    items: list[TransferResult]
    next_cursor: str | None


class TransferService:
    def __init__(
        self,
        *,
        transfers: TransferRepository,
        payments: PaymentService,
        payment_rows: PaymentRepository,
        provider: PayoutProvider,
        cipher: FieldCipher | None,
        settings: Settings,
    ) -> None:
        self._transfers = transfers
        self._payments = payments
        self._payment_rows = payment_rows
        self._provider = provider
        self._cipher = cipher
        self._settings = settings

    # ---- Starting

    async def create_transfer(
        self, user: User, idempotency_key: str, request: NewTransfer
    ) -> TransferResult:
        request_hash = request.request_hash()
        existing = await self._transfers.get_by_key(user.id, idempotency_key)
        if existing is not None:
            return await self._replay(user, existing, request_hash)
        if self._cipher is None or self._settings.payout_provider == "none":
            # Never take money that can't be paid out.
            raise BeneficiariesUnavailableError(
                "Paying beneficiaries isn't available right now.", code="transfers_unavailable"
            )

        await self._transfers.lock_user(user.id)
        beneficiary = await self._transfers.get_beneficiary(request.beneficiary_id)
        if beneficiary is None or beneficiary.user_id != user.id or beneficiary.removed_at:
            raise BeneficiaryNotFoundError
        await self._check_limits(user, request, beneficiary.id, beneficiary.created_at)

        transfer = BeneficiaryTransfer(
            user_id=user.id,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            beneficiary_id=beneficiary.id,
            beneficiary_name=beneficiary.name,
            bank_name=beneficiary.bank_name,
            ifsc=beneficiary.ifsc,
            account_last4=beneficiary.account_last4,
            amount_paise=request.amount_paise,
            note=request.note,
            status=TransferStatus.AWAITING_PAYMENT,
        )
        payment = await self._payments.create_payment(
            user,
            idempotency_key,
            NewPayment(
                amount_paise=request.amount_paise,
                card_id=request.card_id,
                description=f"To {beneficiary.name}"[:100],
                method=request.method,
            ),
        )
        transfer.payment_id = payment.payment.id
        if not await self._transfers.add_if_absent(transfer):
            # Same key sent twice at once: the other request won.
            winner = await self._transfers.get_by_key(user.id, idempotency_key)
            if winner is None:
                raise ConflictError("Try again", code="conflict")
            return await self._replay(user, winner, request_hash)
        await self._transfers.flush()
        return TransferResult(transfer, payment)

    async def _check_limits(
        self,
        user: User,
        request: NewTransfer,
        beneficiary_id: uuid.UUID,
        beneficiary_added_at: datetime,
    ) -> None:
        amount = request.amount_paise
        if amount < MIN_TRANSFER_PAISE:
            raise InvalidInputError(
                f"Send at least {format_rupees(MIN_TRANSFER_PAISE)}.", code="amount_too_small"
            )
        now = utcnow()
        daily = self._settings.transfer_daily_limit_paise
        if await self._transfers.sent_since(user.id, now - timedelta(days=1)) + amount > daily:
            raise InvalidInputError(
                f"You can send up to {format_rupees(daily)} to beneficiaries in 24 hours.",
                code="transfer_daily_limit",
            )
        hours = self._settings.new_beneficiary_hours
        new_since = now - timedelta(hours=hours)
        if hours and beneficiary_added_at > new_since:
            limit = self._settings.new_beneficiary_limit_paise
            sent = await self._transfers.sent_since(
                user.id, new_since, beneficiary_id=beneficiary_id
            )
            if sent + amount > limit:
                raise InvalidInputError(
                    f"For your safety, you can send up to {format_rupees(limit)} to a new "
                    f"beneficiary in the first {hours} hours after adding them.",
                    code="new_beneficiary_limit",
                )

    async def _replay(
        self, user: User, transfer: BeneficiaryTransfer, request_hash: str
    ) -> TransferResult:
        if transfer.request_hash != request_hash:
            raise ConflictError(
                "This Idempotency-Key was already used for a different payment",
                code="idempotency_key_reused",
            )
        return TransferResult(transfer, await self._payments.load(user, transfer.payment_id))

    # ---- Following up

    async def verify_transfer(
        self, user: User, transfer_id: uuid.UUID, *, gateway_payment_id: str, signature: str
    ) -> TransferResult:
        """Checkout's result for the transfer's payment; then the bank account is paid."""
        transfer = await self._transfers.get(user.id, transfer_id)
        if transfer is None:
            raise TransferNotFoundError
        payment = await self._payments.verify_payment(
            user, transfer.payment_id, gateway_payment_id=gateway_payment_id, signature=signature
        )
        return await self._progress(user, transfer, payment)

    async def get_transfer(self, user: User, transfer_id: uuid.UUID) -> TransferResult:
        """Polling: checks the payment with the gateway and the payout with the provider,
        then returns the transfer."""
        transfer = await self._transfers.get(user.id, transfer_id)
        if transfer is None:
            raise TransferNotFoundError
        payment = await self._payments.get_payment(user, transfer.payment_id)
        return await self._progress(user, transfer, payment)

    async def list_transfers(self, user: User, *, limit: int, cursor: str | None) -> TransferPage:
        """Newest first; pass `next_cursor` back for more. Only reads what's saved."""
        rows = await self._transfers.list_for_user(
            user.id, before=decode_cursor(cursor) if cursor else None, limit=limit + 1
        )
        page = rows[:limit]
        items = [
            TransferResult(row, await self._payments.load(user, row.payment_id)) for row in page
        ]
        last = page[-1] if page and len(rows) > limit else None
        return TransferPage(
            items=items, next_cursor=encode_cursor(last.created_at, last.id) if last else None
        )

    async def settle_payment(self, payment: Payment) -> None:
        """Webhooks: a payment changed. If it pays a beneficiary, carry on with that
        transfer. The caller holds the payment's row lock."""
        transfer = await self._transfers.get_by_payment_id(payment.id, for_update=True)
        if transfer is not None:
            await self._advance(transfer, payment)

    async def recheck(self, transfer_id: uuid.UUID) -> None:
        """Background sweep (and admins later): check a transfer that isn't finished, as
        the user's open app does. For a transfer the bank refused, carries on with the
        user's refund if it hasn't gone through. Never pays or refunds twice."""
        transfer = await self._transfers.get_any(transfer_id)
        if transfer is None:
            raise TransferNotFoundError
        owner = await self._transfers.get_user(transfer.user_id)
        payment = await self._payment_rows.get(
            transfer.user_id, transfer.payment_id, for_update=True
        )
        if owner is None or payment is None:  # pragma: no cover  (foreign keys)
            raise TransferNotFoundError
        if not self.can_recheck(transfer, payment):
            raise ConflictError("This transfer is already final", code="transfer_settled")
        if self._is_settled(transfer):
            await self._payments.follow_up_refund(
                payment, reason=transfer.failure_code or "bank_rejected"
            )
            return
        result = await self._payments.get_payment(owner, payment.id)
        await self._progress(owner, transfer, result)

    @classmethod
    def can_recheck(cls, transfer: BeneficiaryTransfer, payment: Payment) -> bool:
        """Whether checking again could still change anything."""
        return not cls._is_settled(transfer) or (
            transfer.status == TransferStatus.FAILED and payment.status == PaymentStatus.SUCCESS
        )

    # ---- Moving a transfer along

    async def _progress(
        self, user: User, transfer: BeneficiaryTransfer, payment: PaymentResult
    ) -> TransferResult:
        if not self._is_settled(transfer):
            locked_payment = await self._payment_rows.get(
                user.id, transfer.payment_id, for_update=True
            )
            locked = await self._transfers.get(user.id, transfer.id, for_update=True)
            if locked_payment is not None and locked is not None:
                await self._advance(locked, locked_payment)
                transfer = locked
                payment = await self._payments.load(user, locked_payment.id)
        return TransferResult(transfer, payment)

    @staticmethod
    def _is_settled(transfer: BeneficiaryTransfer) -> bool:
        """Nothing can change it any more. A failed payment can still succeed late (a
        retry in checkout on the same order), so only other failures are settled."""
        return transfer.status == TransferStatus.SUCCESS or (
            transfer.status == TransferStatus.FAILED and transfer.failure_code != "payment_failed"
        )

    async def _advance(self, transfer: BeneficiaryTransfer, payment: Payment) -> None:
        """Both rows are locked by the caller."""
        if self._is_settled(transfer):
            # Money that arrives for a transfer that has already failed goes back.
            if transfer.status == TransferStatus.FAILED:
                await self._payments.refund_payment(payment, reason=transfer.failure_code or "")
            return
        if transfer.status == TransferStatus.PROCESSING:
            await self._check_payout(transfer)
        elif payment.status == PaymentStatus.SUCCESS:
            # Saved before calling the provider: if the call fails, the transfer stays
            # processing and the next check asks the provider before paying again.
            transfer.status = TransferStatus.PROCESSING
            transfer.failure_code = None
            transfer.sent_at = utcnow()
            await self._transfers.flush()
            await self._send_payout(transfer)
        elif payment.status in {PaymentStatus.FAILED, PaymentStatus.REFUNDED}:
            self._fail(transfer, "payment_failed")
        if transfer.status == TransferStatus.FAILED and transfer.failure_code == "bank_rejected":
            await self._payments.refund_payment(payment, reason="bank_rejected")
        await self._transfers.flush()

    async def _send_payout(self, transfer: BeneficiaryTransfer) -> None:
        beneficiary = await self._transfers.get_beneficiary(transfer.beneficiary_id)
        if beneficiary is None or self._cipher is None:  # pragma: no cover  (foreign key)
            logger.error("Transfer %s has no beneficiary to pay", transfer.id)
            return
        try:
            outcome = await self._provider.send_payout(
                PayoutRequest(
                    reference=transfer.id.hex,
                    account_number=decrypt_account_number(self._cipher, beneficiary),
                    ifsc=transfer.ifsc,
                    name=transfer.beneficiary_name,
                    amount_paise=transfer.amount_paise,
                    note=transfer.note,
                )
            )
        except PayoutProviderError:
            logger.warning("Payout for transfer %s not confirmed by the provider", transfer.id)
            return
        self._apply_outcome(transfer, outcome)

    async def _check_payout(self, transfer: BeneficiaryTransfer) -> None:
        try:
            outcome = await self._provider.payout_status(transfer.id.hex)
        except PayoutProviderError:
            logger.warning("Couldn't check transfer %s with the provider", transfer.id)
            return
        if outcome is None:
            # The provider never got it (the first call failed): send it now.
            await self._send_payout(transfer)
            return
        self._apply_outcome(transfer, outcome)

    def _apply_outcome(self, transfer: BeneficiaryTransfer, outcome: PayoutOutcome) -> None:
        match outcome.state:
            case PayoutState.SUCCESS:
                transfer.status = TransferStatus.SUCCESS
                transfer.utr = outcome.utr
                transfer.completed_at = utcnow()
            case PayoutState.FAILED:
                logger.warning("Bank refused transfer %s: %s", transfer.id, outcome.reason)
                self._fail(transfer, "bank_rejected")
            case PayoutState.PENDING:
                if outcome.utr:
                    transfer.utr = outcome.utr

    @staticmethod
    def _fail(transfer: BeneficiaryTransfer, code: str) -> None:
        transfer.status = TransferStatus.FAILED
        transfer.failure_code = code
        transfer.completed_at = utcnow()
