import uuid
from datetime import datetime

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.enums import PaymentStatus, RefundStatus, TransferStatus
from app.modules.beneficiaries.models import Beneficiary, BeneficiaryTransfer
from app.modules.payments.models import Payment
from app.modules.users.models import User

# Transfers that count towards the limits: everything except failed ones.
_COUNTED = (TransferStatus.AWAITING_PAYMENT, TransferStatus.PROCESSING, TransferStatus.SUCCESS)


class TransferRepository:
    """Lookups are scoped to the user, except by payment (webhooks have no user) and for
    the background sweep."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def flush(self) -> None:
        await self._session.flush()

    async def lock_user(self, user_id: uuid.UUID) -> None:
        """Lock the user's row until the transaction ends, so two transfers started at
        the same moment are checked against the limits one at a time."""
        await self._session.scalar(select(User.id).where(User.id == user_id).with_for_update())

    async def get_user(self, user_id: uuid.UUID) -> User | None:
        return await self._session.get(User, user_id)

    async def get_beneficiary(self, beneficiary_id: uuid.UUID) -> Beneficiary | None:
        """Any status: a transfer still pays a beneficiary removed after it was started."""
        return await self._session.get(Beneficiary, beneficiary_id)

    async def sent_since(
        self, user_id: uuid.UUID, since: datetime, *, beneficiary_id: uuid.UUID | None = None
    ) -> int:
        """Paise in transfers started since `since` that haven't failed."""
        query = select(func.coalesce(func.sum(BeneficiaryTransfer.amount_paise), 0)).where(
            BeneficiaryTransfer.user_id == user_id,
            BeneficiaryTransfer.created_at >= since,
            BeneficiaryTransfer.status.in_(_COUNTED),
        )
        if beneficiary_id is not None:
            query = query.where(BeneficiaryTransfer.beneficiary_id == beneficiary_id)
        return int(await self._session.scalar(query) or 0)

    async def get_by_key(self, user_id: uuid.UUID, key: str) -> BeneficiaryTransfer | None:
        result: BeneficiaryTransfer | None = await self._session.scalar(
            select(BeneficiaryTransfer).where(
                BeneficiaryTransfer.user_id == user_id,
                BeneficiaryTransfer.idempotency_key == key,
            )
        )
        return result

    async def get(
        self, user_id: uuid.UUID, transfer_id: uuid.UUID, *, for_update: bool = False
    ) -> BeneficiaryTransfer | None:
        query = select(BeneficiaryTransfer).where(
            BeneficiaryTransfer.user_id == user_id, BeneficiaryTransfer.id == transfer_id
        )
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        result: BeneficiaryTransfer | None = await self._session.scalar(query)
        return result

    async def get_any(self, transfer_id: uuid.UUID) -> BeneficiaryTransfer | None:
        """Any user's transfer (background sweep, admins)."""
        return await self._session.get(BeneficiaryTransfer, transfer_id)

    async def get_by_payment_id(
        self, payment_id: uuid.UUID, *, for_update: bool = False
    ) -> BeneficiaryTransfer | None:
        query = select(BeneficiaryTransfer).where(BeneficiaryTransfer.payment_id == payment_id)
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        result: BeneficiaryTransfer | None = await self._session.scalar(query)
        return result

    async def add_if_absent(self, transfer: BeneficiaryTransfer) -> bool:
        """False if this user already used the Idempotency-Key."""
        try:
            async with self._session.begin_nested():
                self._session.add(transfer)
        except IntegrityError:
            return False
        return True

    async def list_for_user(
        self, user_id: uuid.UUID, *, before: tuple[datetime, uuid.UUID] | None, limit: int
    ) -> list[BeneficiaryTransfer]:
        """Newest first. Leaves out those whose checkout was never completed."""
        query = (
            select(BeneficiaryTransfer)
            .join(Payment, Payment.id == BeneficiaryTransfer.payment_id)
            .where(BeneficiaryTransfer.user_id == user_id, Payment.status != PaymentStatus.CREATED)
        )
        if before is not None:
            created_at, transfer_id = before
            query = query.where(
                or_(
                    BeneficiaryTransfer.created_at < created_at,
                    and_(
                        BeneficiaryTransfer.created_at == created_at,
                        BeneficiaryTransfer.id < transfer_id,
                    ),
                )
            )
        result = await self._session.scalars(
            query.order_by(
                BeneficiaryTransfer.created_at.desc(), BeneficiaryTransfer.id.desc()
            ).limit(limit)
        )
        return list(result)

    async def unfinished_ids(
        self, *, changed_before: datetime, created_after: datetime, limit: int
    ) -> list[uuid.UUID]:
        """Transfers the background sweep should check, least recently changed first:
        - waiting for the bank's answer;
        - refused by the bank while the user's money hasn't been given back, unless the
          gateway refused the refund (that needs a person);
        - still awaiting payment, created after created_after (checkout may have been paid
          while the app was closed; older orders have expired).
        Only those unchanged since changed_before, so an open app finishes its own."""
        query = (
            select(BeneficiaryTransfer.id)
            .join(Payment, Payment.id == BeneficiaryTransfer.payment_id)
            .where(
                BeneficiaryTransfer.updated_at < changed_before,
                or_(
                    BeneficiaryTransfer.status == TransferStatus.PROCESSING,
                    and_(
                        BeneficiaryTransfer.status == TransferStatus.FAILED,
                        Payment.status == PaymentStatus.SUCCESS,
                        or_(
                            Payment.refund_status.is_(None),
                            Payment.refund_status != RefundStatus.FAILED,
                        ),
                    ),
                    and_(
                        BeneficiaryTransfer.status == TransferStatus.AWAITING_PAYMENT,
                        BeneficiaryTransfer.created_at > created_after,
                    ),
                ),
            )
            .order_by(BeneficiaryTransfer.updated_at, BeneficiaryTransfer.id)
            .limit(limit)
        )
        return list(await self._session.scalars(query))
