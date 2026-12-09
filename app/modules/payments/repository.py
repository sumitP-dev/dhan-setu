import uuid
from datetime import datetime

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.enums import PaymentStatus
from app.modules.cards.models import Card
from app.modules.payments.models import GatewayCustomer, Payment, PaymentEvent


class GatewayCustomerRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_for_user(
        self, user_id: uuid.UUID, *, for_update: bool = False
    ) -> GatewayCustomer | None:
        query = select(GatewayCustomer).where(GatewayCustomer.user_id == user_id)
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        return await self._session.scalar(query)

    async def add_if_absent(self, customer: GatewayCustomer) -> bool:
        """False if a row for this user (or this gateway customer) already exists."""
        try:
            async with self._session.begin_nested():
                self._session.add(customer)
        except IntegrityError:
            return False
        return True


class PaymentRepository:
    """User-facing lookups are scoped to the user; by-order lookups are for the gateway
    (webhooks), which has no user."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_key(self, user_id: uuid.UUID, key: str) -> Payment | None:
        return await self._session.scalar(
            select(Payment).where(Payment.user_id == user_id, Payment.idempotency_key == key)
        )

    async def count_since(self, user_id: uuid.UUID, since: datetime) -> int:
        count = await self._session.scalar(
            select(func.count())
            .select_from(Payment)
            .where(Payment.user_id == user_id, Payment.created_at >= since)
        )
        return count or 0

    async def list_for_user(
        self,
        user_id: uuid.UUID,
        *,
        statuses: tuple[PaymentStatus, ...],
        before: tuple[datetime, uuid.UUID] | None,
        limit: int,
    ) -> list[tuple[Payment, Card | None]]:
        """The user's payments in `statuses`, newest first, each with the card it used.
        `before` is the (created_at, id) of the last payment already shown."""
        query = (
            select(Payment, Card)
            .outerjoin(Card, and_(Card.id == Payment.card_id, Card.user_id == Payment.user_id))
            .where(Payment.user_id == user_id, Payment.status.in_(statuses))
        )
        if before is not None:
            created_at, payment_id = before
            query = query.where(
                or_(
                    Payment.created_at < created_at,
                    and_(Payment.created_at == created_at, Payment.id < payment_id),
                )
            )
        result = await self._session.execute(
            query.order_by(Payment.created_at.desc(), Payment.id.desc()).limit(limit)
        )
        return [(row[0], row[1]) for row in result.all()]

    async def get(
        self, user_id: uuid.UUID, payment_id: uuid.UUID, *, for_update: bool = False
    ) -> Payment | None:
        query = select(Payment).where(Payment.user_id == user_id, Payment.id == payment_id)
        if for_update:
            # Verify, polling and webhooks for one payment run one at a time.
            query = query.with_for_update().execution_options(populate_existing=True)
        return await self._session.scalar(query)

    async def get_by_order_id(self, order_id: str, *, for_update: bool = False) -> Payment | None:
        query = select(Payment).where(Payment.gateway_order_id == order_id)
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        return await self._session.scalar(query)

    async def get_by_gateway_payment_id(
        self, gateway_payment_id: str, *, for_update: bool = False
    ) -> Payment | None:
        query = select(Payment).where(Payment.gateway_payment_id == gateway_payment_id)
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        return await self._session.scalar(query)

    async def add_if_absent(self, payment: Payment) -> bool:
        try:
            async with self._session.begin_nested():
                self._session.add(payment)
        except IntegrityError:
            return False
        return True

    def add_event(self, event: PaymentEvent) -> None:
        self._session.add(event)

    async def events(self, payment_id: uuid.UUID) -> list[PaymentEvent]:
        result = await self._session.scalars(
            select(PaymentEvent)
            .where(PaymentEvent.payment_id == payment_id)
            .order_by(PaymentEvent.created_at)
        )
        return list(result)

    async def flush(self) -> None:
        await self._session.flush()
