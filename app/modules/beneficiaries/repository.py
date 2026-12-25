import uuid
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.enums import BeneficiaryStatus
from app.modules.beneficiaries.models import BankAccountVerification, Beneficiary


class BeneficiaryRepository:
    """Every lookup is scoped to the user."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def flush(self) -> None:
        await self._session.flush()

    def add(self, row: BankAccountVerification | Beneficiary) -> None:
        self._session.add(row)

    # ---- Verifications

    async def count_verifications_since(self, user_id: uuid.UUID, since: datetime) -> int:
        count = await self._session.scalar(
            select(func.count())
            .select_from(BankAccountVerification)
            .where(
                BankAccountVerification.user_id == user_id,
                BankAccountVerification.created_at >= since,
            )
        )
        return count or 0

    async def get_verification(
        self, user_id: uuid.UUID, verification_id: uuid.UUID, *, for_update: bool = False
    ) -> BankAccountVerification | None:
        query = select(BankAccountVerification).where(
            BankAccountVerification.id == verification_id,
            BankAccountVerification.user_id == user_id,
        )
        if for_update:
            query = query.with_for_update()
        result: BankAccountVerification | None = await self._session.scalar(query)
        return result

    # ---- Beneficiaries

    async def insert_beneficiary(self, beneficiary: Beneficiary) -> bool:
        """False if the account is already saved (a request racing this one)."""
        try:
            async with self._session.begin_nested():
                self._session.add(beneficiary)
        except IntegrityError:
            return False
        return True

    async def count_active(self, user_id: uuid.UUID) -> int:
        count = await self._session.scalar(
            select(func.count())
            .select_from(Beneficiary)
            .where(Beneficiary.user_id == user_id, Beneficiary.status == BeneficiaryStatus.ACTIVE)
        )
        return count or 0

    async def list_active(self, user_id: uuid.UUID) -> list[Beneficiary]:
        rows = await self._session.scalars(
            select(Beneficiary)
            .where(Beneficiary.user_id == user_id, Beneficiary.status == BeneficiaryStatus.ACTIVE)
            .order_by(Beneficiary.created_at.desc(), Beneficiary.id.desc())
        )
        return list(rows)

    async def get(
        self, user_id: uuid.UUID, beneficiary_id: uuid.UUID, *, active_only: bool = True
    ) -> Beneficiary | None:
        query = select(Beneficiary).where(
            Beneficiary.id == beneficiary_id, Beneficiary.user_id == user_id
        )
        if active_only:
            query = query.where(Beneficiary.status == BeneficiaryStatus.ACTIVE)
        result: Beneficiary | None = await self._session.scalar(query)
        return result

    async def get_active_by_account(
        self, user_id: uuid.UUID, account_hash: str
    ) -> Beneficiary | None:
        result: Beneficiary | None = await self._session.scalar(
            select(Beneficiary).where(
                Beneficiary.user_id == user_id,
                Beneficiary.account_hash == account_hash,
                Beneficiary.status == BeneficiaryStatus.ACTIVE,
            )
        )
        return result
