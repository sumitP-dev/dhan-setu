import uuid
from datetime import datetime

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.enums import BillPaymentStatus, PaymentStatus, RefundStatus
from app.modules.bbps.models import BillFetch, BillPayment
from app.modules.payments.models import Payment
from app.modules.users.models import User


class BbpsRepository:
    """Lookups are scoped to the user, except by payment (webhooks have no user)."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ---- Fetched bills

    async def count_fetches_since(self, user_id: uuid.UUID, since: datetime) -> int:
        count = await self._session.scalar(
            select(func.count())
            .select_from(BillFetch)
            .where(BillFetch.user_id == user_id, BillFetch.created_at >= since)
        )
        return count or 0

    async def get_fetch(
        self, user_id: uuid.UUID, fetch_id: uuid.UUID, *, for_update: bool = False
    ) -> BillFetch | None:
        query = select(BillFetch).where(BillFetch.user_id == user_id, BillFetch.id == fetch_id)
        if for_update:
            # Two payments of one bill are started one at a time.
            query = query.with_for_update().execution_options(populate_existing=True)
        return await self._session.scalar(query)

    def add_fetch(self, fetch: BillFetch) -> None:
        self._session.add(fetch)

    # ---- Bill payments

    async def get_by_key(self, user_id: uuid.UUID, key: str) -> BillPayment | None:
        return await self._session.scalar(
            select(BillPayment).where(
                BillPayment.user_id == user_id, BillPayment.idempotency_key == key
            )
        )

    async def get(
        self, user_id: uuid.UUID, bill_payment_id: uuid.UUID, *, for_update: bool = False
    ) -> BillPayment | None:
        query = select(BillPayment).where(
            BillPayment.user_id == user_id, BillPayment.id == bill_payment_id
        )
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        return await self._session.scalar(query)

    async def get_any(self, bill_payment_id: uuid.UUID) -> BillPayment | None:
        """Any user's bill payment (admins)."""
        return await self._session.get(BillPayment, bill_payment_id)

    async def get_user(self, user_id: uuid.UUID) -> User | None:
        return await self._session.get(User, user_id)

    async def get_by_payment_id(
        self, payment_id: uuid.UUID, *, for_update: bool = False
    ) -> BillPayment | None:
        query = select(BillPayment).where(BillPayment.payment_id == payment_id)
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        return await self._session.scalar(query)

    async def bill_paid_or_paying(
        self, fetch_id: uuid.UUID, *, other_than: uuid.UUID | None = None
    ) -> bool:
        """Has this fetched bill been paid to the biller, or is it being paid?"""
        query = select(BillPayment.id).where(
            BillPayment.bill_fetch_id == fetch_id,
            BillPayment.status.in_((BillPaymentStatus.PROCESSING, BillPaymentStatus.SUCCESS)),
        )
        if other_than is not None:
            query = query.where(BillPayment.id != other_than)
        return await self._session.scalar(query.limit(1)) is not None

    async def add_if_absent(self, bill_payment: BillPayment) -> bool:
        """False if this user already used the Idempotency-Key."""
        try:
            async with self._session.begin_nested():
                self._session.add(bill_payment)
        except IntegrityError:
            return False
        return True

    async def list_for_user(
        self,
        user_id: uuid.UUID,
        *,
        before: tuple[datetime, uuid.UUID] | None,
        limit: int,
    ) -> list[BillPayment]:
        """Newest first. Leaves out those whose checkout was never completed."""
        query = (
            select(BillPayment)
            .join(Payment, Payment.id == BillPayment.payment_id)
            .where(BillPayment.user_id == user_id, Payment.status != PaymentStatus.CREATED)
        )
        if before is not None:
            created_at, bill_payment_id = before
            query = query.where(
                or_(
                    BillPayment.created_at < created_at,
                    and_(BillPayment.created_at == created_at, BillPayment.id < bill_payment_id),
                )
            )
        result = await self._session.scalars(
            query.order_by(BillPayment.created_at.desc(), BillPayment.id.desc()).limit(limit)
        )
        return list(result)

    async def unfinished_ids(
        self, *, changed_before: datetime, created_after: datetime, limit: int
    ) -> list[uuid.UUID]:
        """Bill payments the background sweep should check, least recently changed first:
        - waiting for the biller's answer;
        - refused by the biller while the user's money hasn't been given back, unless the
          gateway refused the refund (that needs a person);
        - still awaiting payment, created after created_after (checkout may have been paid
          while the app was closed; older orders have expired).
        Only those unchanged since changed_before, so an open app finishes its own."""
        query = (
            select(BillPayment.id)
            .join(Payment, Payment.id == BillPayment.payment_id)
            .where(
                BillPayment.updated_at < changed_before,
                or_(
                    BillPayment.status == BillPaymentStatus.PROCESSING,
                    and_(
                        BillPayment.status == BillPaymentStatus.FAILED,
                        Payment.status == PaymentStatus.SUCCESS,
                        or_(
                            Payment.refund_status.is_(None),
                            Payment.refund_status != RefundStatus.FAILED,
                        ),
                    ),
                    and_(
                        BillPayment.status == BillPaymentStatus.AWAITING_PAYMENT,
                        BillPayment.created_at > created_after,
                    ),
                ),
            )
            .order_by(BillPayment.updated_at, BillPayment.id)
            .limit(limit)
        )
        return list(await self._session.scalars(query))

    async def flush(self) -> None:
        await self._session.flush()
