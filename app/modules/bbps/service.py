import hashlib
import json
import logging
import re
import uuid
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta

from app.common.enums import BillCategory, BillPaymentStatus, PaymentMethod, PaymentStatus
from app.common.exceptions import (
    ConflictError,
    InvalidInputError,
    NotFoundError,
    TooManyRequestsError,
)
from app.core.config import Settings
from app.core.database import utcnow
from app.modules.bbps.models import BillFetch, BillPayment
from app.modules.bbps.provider import BbpsProvider
from app.modules.bbps.provider.base import (
    BbpsProviderError,
    Biller,
    BillPaymentOutcome,
    BillPaymentRequest,
    BillPaymentState,
    is_biller_id,
)
from app.modules.bbps.repository import BbpsRepository
from app.modules.payments.cursor import decode_cursor, encode_cursor
from app.modules.payments.models import Payment
from app.modules.payments.repository import PaymentRepository
from app.modules.payments.service import NewPayment, PaymentResult, PaymentService
from app.modules.users.models import User

logger = logging.getLogger(__name__)

CATEGORY_NAMES: dict[BillCategory, str] = {
    BillCategory.ELECTRICITY: "Electricity",
    BillCategory.MOBILE_POSTPAID: "Mobile postpaid",
    BillCategory.BROADBAND: "Broadband",
    BillCategory.DTH: "DTH",
    BillCategory.GAS: "Piped gas",
    BillCategory.WATER: "Water",
}

BILL_FAILURE_MESSAGES = {
    "payment_failed": "The payment didn't go through. No money was taken.",
    "biller_declined": "The biller didn't accept this payment. Your money is being refunded.",
    "bill_already_paid": "This bill was already paid. Your money is being refunded.",
}


def biller_not_found() -> NotFoundError:
    return NotFoundError("Biller not found", code="biller_not_found")


def bill_not_found() -> NotFoundError:
    return NotFoundError("Bill not found", code="bill_not_found")


def bill_payment_not_found() -> NotFoundError:
    return NotFoundError("Bill payment not found", code="bill_payment_not_found")


def format_rupees(paise: int) -> str:
    rupees, rest = divmod(paise, 100)
    return f"₹{rupees:,}" if rest == 0 else f"₹{rupees:,}.{rest:02d}"


def check_params(biller: Biller, params: Mapping[str, str]) -> dict[str, str]:
    """The account details, exactly the ones this biller asks for, each in its format."""
    expected = {param.key for param in biller.params}
    if set(params) != expected:
        names = ", ".join(param.label for param in biller.params)
        raise InvalidInputError(f"Enter {names}.", code="invalid_bill_details")
    clean: dict[str, str] = {}
    for param in biller.params:
        value = params[param.key].strip()
        if re.fullmatch(param.pattern, value) is None:
            raise InvalidInputError(
                f"Check the {param.label}: {param.hint}.", code="invalid_bill_details"
            )
        clean[param.key] = value
    return clean


@dataclass(frozen=True, slots=True)
class NewBillPayment:
    """Pay a fetched bill (bill_id), or a biller that sends no bill (biller_id, params and
    an amount the user chose)."""

    method: PaymentMethod
    card_id: uuid.UUID | None
    bill_id: uuid.UUID | None = None
    biller_id: str | None = None
    params: Mapping[str, str] | None = None
    amount_paise: int | None = None

    def request_hash(self) -> str:
        fields = {
            "method": str(self.method),
            "card_id": str(self.card_id) if self.card_id else None,
            "bill_id": str(self.bill_id) if self.bill_id else None,
            "biller_id": self.biller_id,
            "params": dict(self.params) if self.params is not None else None,
            "amount_paise": self.amount_paise,
        }
        canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class BillPaymentResult:
    bill_payment: BillPayment
    payment: PaymentResult


@dataclass(frozen=True, slots=True)
class BillPaymentPage:
    items: list[BillPaymentResult]
    next_cursor: str | None


class BbpsService:
    """Bill payments through BBPS (Bharat Connect).

    1. fetch_bill: the biller's bill for the user's account, saved so its amount can't be
       changed by the app. (Billers that send no bill, like DTH recharges, skip this.)
    2. create_bill_payment: an ordinary card or UPI payment for that amount (one gateway
       order), tied to the bill. The app opens checkout as for any payment.
    3. verify_bill_payment / get_bill_payment / payment webhooks: once that payment has
       succeeded, the biller is paid through the provider, quoting our own reference so
       asking twice never pays twice. If the biller refuses, the user is refunded.

    Locks are always taken payment first, then bill payment, like the payment's own
    verify, polling and webhook paths.
    """

    def __init__(
        self,
        *,
        bills: BbpsRepository,
        payments: PaymentService,
        payment_rows: PaymentRepository,
        provider: BbpsProvider,
        settings: Settings,
    ) -> None:
        self._bills = bills
        self._payments = payments
        self._payment_rows = payment_rows
        self._provider = provider
        self._settings = settings

    # ---- Billers

    async def categories(self) -> list[tuple[BillCategory, int]]:
        counts = Counter(biller.category for biller in await self._provider.list_billers())
        return [(category, counts[category]) for category in BillCategory if counts[category]]

    async def billers(self, *, category: BillCategory | None, query: str | None) -> list[Biller]:
        text = (query or "").strip().casefold()
        return sorted(
            (
                biller
                for biller in await self._provider.list_billers()
                if (category is None or biller.category == category)
                and (not text or text in biller.name.casefold())
            ),
            key=lambda biller: biller.name.casefold(),
        )

    async def biller(self, biller_id: str) -> Biller:
        if not is_biller_id(biller_id):
            raise biller_not_found()
        for biller in await self._provider.list_billers():
            if biller.id == biller_id:
                return biller
        raise biller_not_found()

    # ---- Bills

    async def fetch_bill(self, user: User, biller_id: str, params: Mapping[str, str]) -> BillFetch:
        biller = await self.biller(biller_id)
        if not biller.fetch_supported:
            raise InvalidInputError(
                "This biller doesn't send bills. Enter the amount to pay.",
                code="bill_fetch_not_supported",
            )
        clean = check_params(biller, params)
        since = utcnow() - timedelta(hours=1)
        if await self._bills.count_fetches_since(user.id, since) >= (
            self._settings.bill_fetches_per_hour
        ):
            raise TooManyRequestsError(
                "Too many bill checks. Try again in a little while.",
                code="bill_fetch_rate_limited",
                retry_after_seconds=int(timedelta(minutes=10).total_seconds()),
            )
        fetched = await self._provider.fetch_bill(biller, clean)
        if fetched.amount_paise <= 0:
            raise InvalidInputError(
                "There's no bill due for this account right now.", code="no_bill_due"
            )
        fetch = BillFetch(
            user_id=user.id,
            biller_id=biller.id,
            biller_name=biller.name,
            category=biller.category,
            params=clean,
            customer_name=fetched.customer_name,
            bill_number=fetched.bill_number,
            bill_date=fetched.bill_date,
            due_date=fetched.due_date,
            amount_paise=fetched.amount_paise,
            provider_reference=fetched.reference,
            expires_at=utcnow() + timedelta(minutes=self._settings.bill_fetch_valid_minutes),
        )
        self._bills.add_fetch(fetch)
        await self._bills.flush()
        return fetch

    # ---- Paying

    async def create_bill_payment(
        self, user: User, idempotency_key: str, request: NewBillPayment
    ) -> BillPaymentResult:
        request_hash = request.request_hash()
        existing = await self._bills.get_by_key(user.id, idempotency_key)
        if existing is not None:
            return await self._replay(user, existing, request_hash)

        bill_payment = await self._new_bill_payment(user, idempotency_key, request_hash, request)
        payment = await self._payments.create_payment(
            user,
            idempotency_key,
            NewPayment(
                amount_paise=bill_payment.amount_paise,
                card_id=request.card_id,
                description=bill_payment.biller_name[:100],
                method=request.method,
            ),
        )
        bill_payment.payment_id = payment.payment.id
        if not await self._bills.add_if_absent(bill_payment):
            # Same key sent twice at once: the other request won.
            winner = await self._bills.get_by_key(user.id, idempotency_key)
            if winner is None:
                raise ConflictError("Try again", code="conflict")
            return await self._replay(user, winner, request_hash)
        await self._bills.flush()
        return BillPaymentResult(bill_payment, payment)

    async def _new_bill_payment(
        self, user: User, key: str, request_hash: str, request: NewBillPayment
    ) -> BillPayment:
        if request.bill_id is not None:
            fetch = await self._bills.get_fetch(user.id, request.bill_id, for_update=True)
            if fetch is None:
                raise bill_not_found()
            if fetch.expires_at <= utcnow():
                raise InvalidInputError(
                    "This bill was fetched a while ago. Fetch it again to pay.",
                    code="bill_expired",
                )
            if await self._bills.bill_paid_or_paying(fetch.id):
                raise ConflictError(
                    "This bill is already paid, or a payment for it is in progress.",
                    code="bill_already_paid",
                )
            return BillPayment(
                user_id=user.id,
                idempotency_key=key,
                request_hash=request_hash,
                bill_fetch_id=fetch.id,
                biller_id=fetch.biller_id,
                biller_name=fetch.biller_name,
                category=fetch.category,
                params=dict(fetch.params),
                customer_name=fetch.customer_name,
                bill_number=fetch.bill_number,
                due_date=fetch.due_date,
                amount_paise=fetch.amount_paise,
                status=BillPaymentStatus.AWAITING_PAYMENT,
            )

        biller = await self.biller(request.biller_id or "")
        if biller.fetch_supported:
            raise InvalidInputError(
                "Fetch the bill first, then pay it.", code="bill_fetch_required"
            )
        params = check_params(biller, request.params or {})
        amount = request.amount_paise or 0
        if not biller.min_amount_paise <= amount <= biller.max_amount_paise:
            raise InvalidInputError(
                f"Enter an amount between {format_rupees(biller.min_amount_paise)} and "
                f"{format_rupees(biller.max_amount_paise)}.",
                code="amount_out_of_range",
            )
        return BillPayment(
            user_id=user.id,
            idempotency_key=key,
            request_hash=request_hash,
            bill_fetch_id=None,
            biller_id=biller.id,
            biller_name=biller.name,
            category=biller.category,
            params=params,
            amount_paise=amount,
            status=BillPaymentStatus.AWAITING_PAYMENT,
        )

    async def verify_bill_payment(
        self,
        user: User,
        bill_payment_id: uuid.UUID,
        *,
        gateway_payment_id: str,
        signature: str,
    ) -> BillPaymentResult:
        """Checkout's result for the bill's payment; then the biller is paid."""
        bill_payment = await self._bills.get(user.id, bill_payment_id)
        if bill_payment is None:
            raise bill_payment_not_found()
        payment = await self._payments.verify_payment(
            user,
            bill_payment.payment_id,
            gateway_payment_id=gateway_payment_id,
            signature=signature,
        )
        return await self._progress(user, bill_payment, payment)

    async def get_bill_payment(self, user: User, bill_payment_id: uuid.UUID) -> BillPaymentResult:
        """Polling: checks the payment with the gateway (as GET /payments/{id} does) and
        the biller's answer with the provider, then returns the bill payment."""
        bill_payment = await self._bills.get(user.id, bill_payment_id)
        if bill_payment is None:
            raise bill_payment_not_found()
        payment = await self._payments.get_payment(user, bill_payment.payment_id)
        return await self._progress(user, bill_payment, payment)

    async def list_bill_payments(
        self, user: User, *, limit: int, cursor: str | None
    ) -> BillPaymentPage:
        """Newest first; pass `next_cursor` back for more. Only reads what's saved."""
        rows = await self._bills.list_for_user(
            user.id, before=decode_cursor(cursor) if cursor else None, limit=limit + 1
        )
        page = rows[:limit]
        items = [
            BillPaymentResult(row, await self._payments.load(user, row.payment_id)) for row in page
        ]
        last = page[-1] if page and len(rows) > limit else None
        return BillPaymentPage(
            items=items,
            next_cursor=encode_cursor(last.created_at, last.id) if last else None,
        )

    async def settle_payment(self, payment: Payment) -> None:
        """Webhooks: a payment changed. If it pays a bill, carry on with that bill. The
        caller holds the payment's row lock."""
        bill_payment = await self._bills.get_by_payment_id(payment.id, for_update=True)
        if bill_payment is not None:
            await self._advance(bill_payment, payment)

    async def recheck(self, bill_payment_id: uuid.UUID) -> None:
        """Admins: check a bill payment that isn't finished now, as the user's app does
        when it's open: its payment with the gateway, then the biller's answer (paying the
        biller if it was never reached). For a bill the biller refused, carries on with the
        user's refund if it hasn't gone through. Never pays or refunds twice."""
        bill_payment = await self._bills.get_any(bill_payment_id)
        if bill_payment is None:
            raise bill_payment_not_found()
        owner = await self._bills.get_user(bill_payment.user_id)
        payment = await self._payment_rows.get(
            bill_payment.user_id, bill_payment.payment_id, for_update=True
        )
        if owner is None or payment is None:  # pragma: no cover  (foreign keys)
            raise bill_payment_not_found()
        if not self.can_recheck(bill_payment, payment):
            raise ConflictError("This bill payment is already final", code="bill_payment_settled")
        if self._is_settled(bill_payment):
            # A 503 if the gateway can't be reached; nothing has changed then.
            await self._payments.follow_up_refund(
                payment, reason=bill_payment.failure_code or "biller_declined"
            )
            return
        result = await self._payments.get_payment(owner, payment.id)
        await self._progress(owner, bill_payment, result)

    @classmethod
    def can_recheck(cls, bill_payment: BillPayment, payment: Payment) -> bool:
        """Whether checking again could still change anything: the bill payment isn't
        final, or the biller refused it and the user's money hasn't been given back."""
        return not cls._is_settled(bill_payment) or (
            bill_payment.status == BillPaymentStatus.FAILED
            and payment.status == PaymentStatus.SUCCESS
        )

    # ---- Moving a bill payment along

    async def _progress(
        self, user: User, bill_payment: BillPayment, payment: PaymentResult
    ) -> BillPaymentResult:
        if not self._is_settled(bill_payment):
            locked_payment = await self._payment_rows.get(
                user.id, bill_payment.payment_id, for_update=True
            )
            locked = await self._bills.get(user.id, bill_payment.id, for_update=True)
            if locked_payment is not None and locked is not None:
                await self._advance(locked, locked_payment)
                bill_payment = locked
                payment = await self._payments.load(user, locked_payment.id)
        return BillPaymentResult(bill_payment, payment)

    @staticmethod
    def _is_settled(bill_payment: BillPayment) -> bool:
        """Nothing can change it any more. A failed payment can still succeed late (a
        retry in checkout on the same order), so only other failures are settled."""
        return bill_payment.status == BillPaymentStatus.SUCCESS or (
            bill_payment.status == BillPaymentStatus.FAILED
            and bill_payment.failure_code != "payment_failed"
        )

    async def _advance(self, bill_payment: BillPayment, payment: Payment) -> None:
        """Both rows are locked by the caller."""
        if self._is_settled(bill_payment):
            # Money that arrives for a bill that has already failed goes back.
            if bill_payment.status == BillPaymentStatus.FAILED:
                await self._payments.refund_payment(payment, reason=bill_payment.failure_code or "")
            return
        if bill_payment.status == BillPaymentStatus.PROCESSING:
            await self._check_with_biller(bill_payment, payment)
        elif payment.status == PaymentStatus.SUCCESS:
            await self._pay_biller(bill_payment, payment)
        elif payment.status in {PaymentStatus.FAILED, PaymentStatus.REFUNDED}:
            self._fail(bill_payment, "payment_failed")
        await self._bills.flush()

    async def _pay_biller(self, bill_payment: BillPayment, payment: Payment) -> None:
        if bill_payment.bill_fetch_id is not None:
            # Locked last (after the payment and bill payment), so two orders for one
            # bill paid at the same moment are checked one at a time.
            await self._bills.get_fetch(
                bill_payment.user_id, bill_payment.bill_fetch_id, for_update=True
            )
        if bill_payment.bill_fetch_id is not None and await self._bills.bill_paid_or_paying(
            bill_payment.bill_fetch_id, other_than=bill_payment.id
        ):
            # Paid twice through two orders (e.g. card, then UPI): keep only the first.
            self._fail(bill_payment, "bill_already_paid")
            await self._payments.refund_payment(payment, reason="bill_already_paid")
            return
        # Saved before calling the provider: if the call fails, the bill payment stays
        # processing and the next check asks the provider before paying again.
        bill_payment.status = BillPaymentStatus.PROCESSING
        bill_payment.failure_code = None
        bill_payment.sent_to_biller_at = utcnow()
        await self._bills.flush()
        await self._send_to_biller(bill_payment, payment)

    async def _send_to_biller(self, bill_payment: BillPayment, payment: Payment) -> None:
        fetch_reference = None
        if bill_payment.bill_fetch_id is not None:
            fetch = await self._bills.get_fetch(bill_payment.user_id, bill_payment.bill_fetch_id)
            fetch_reference = fetch.provider_reference if fetch else None
        try:
            outcome = await self._provider.pay_bill(
                BillPaymentRequest(
                    reference=bill_payment.id.hex,
                    biller_id=bill_payment.biller_id,
                    params=dict(bill_payment.params),
                    amount_paise=bill_payment.amount_paise,
                    fetch_reference=fetch_reference,
                )
            )
        except BbpsProviderError:
            logger.warning("Bill payment %s not confirmed by the provider", bill_payment.id)
            return
        await self._apply_outcome(bill_payment, payment, outcome)

    async def _check_with_biller(self, bill_payment: BillPayment, payment: Payment) -> None:
        try:
            outcome = await self._provider.payment_status(bill_payment.id.hex)
        except BbpsProviderError:
            logger.warning("Couldn't check bill payment %s with the provider", bill_payment.id)
            return
        if outcome is None:
            # The provider never got it (the first call failed): send it now.
            await self._send_to_biller(bill_payment, payment)
            return
        await self._apply_outcome(bill_payment, payment, outcome)

    async def _apply_outcome(
        self, bill_payment: BillPayment, payment: Payment, outcome: BillPaymentOutcome
    ) -> None:
        match outcome.state:
            case BillPaymentState.SUCCESS:
                bill_payment.status = BillPaymentStatus.SUCCESS
                bill_payment.bbps_txn_ref = outcome.txn_ref
                bill_payment.completed_at = utcnow()
            case BillPaymentState.FAILED:
                logger.warning(
                    "Biller refused bill payment %s: %s", bill_payment.id, outcome.reason
                )
                self._fail(bill_payment, "biller_declined")
                await self._payments.refund_payment(payment, reason="biller_declined")
            case BillPaymentState.PENDING:
                if outcome.txn_ref:
                    bill_payment.bbps_txn_ref = outcome.txn_ref

    @staticmethod
    def _fail(bill_payment: BillPayment, code: str) -> None:
        bill_payment.status = BillPaymentStatus.FAILED
        bill_payment.failure_code = code
        bill_payment.completed_at = utcnow()

    async def _replay(
        self, user: User, bill_payment: BillPayment, request_hash: str
    ) -> BillPaymentResult:
        if bill_payment.request_hash != request_hash:
            raise ConflictError(
                "This Idempotency-Key was already used for a different payment",
                code="idempotency_key_reused",
            )
        return BillPaymentResult(
            bill_payment, await self._payments.load(user, bill_payment.payment_id)
        )
