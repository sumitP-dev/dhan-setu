"""Background follow-up of transfers nobody is watching.

Every few minutes this does for each unfinished transfer what TransferService.recheck
does: asks the gateway about its payment, asks the payout provider whether the bank
account was paid (paying it if the provider never got it), and carries on with a refund
that didn't go through. recheck never pays or refunds twice, and takes the same row locks
as the app and webhooks, so running at the same time as either is safe.

Each transfer gets its own transaction: one that fails is logged and left for the next
run, and the rest go ahead.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.exceptions import ConflictError
from app.core.config import Settings
from app.core.database import utcnow
from app.core.encryption import FieldCipher
from app.modules.bbps.sweeper import SweepReport
from app.modules.beneficiaries.models import BeneficiaryTransfer
from app.modules.beneficiaries.payout import PayoutProvider
from app.modules.beneficiaries.transfer_repository import TransferRepository
from app.modules.beneficiaries.transfers import TransferService
from app.modules.cards.repository import CardRepository
from app.modules.payments.gateway import PaymentGateway
from app.modules.payments.models import Payment
from app.modules.payments.repository import PaymentRepository
from app.modules.payments.service import SYNC_WINDOW, PaymentService

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TransferSweeper:
    session_factory: async_sessionmaker[AsyncSession]
    gateway: PaymentGateway
    provider: PayoutProvider
    cipher: FieldCipher | None
    settings: Settings

    async def run(self) -> None:
        """One run, for run_periodically."""
        await self.sweep()

    async def sweep(self) -> SweepReport:
        report = SweepReport()
        ids = await self._unfinished_ids()
        report.more = len(ids) == self.settings.transfer_sweep_batch_size
        for transfer_id in ids:
            report.checked += 1
            try:
                if await self._check(transfer_id):
                    report.changed += 1
            except Exception:
                report.errors += 1
                logger.exception("Background check of transfer %s failed", transfer_id)
        if report.checked:
            logger.info(
                "Transfer sweep: %d checked, %d changed, %d failed%s",
                report.checked,
                report.changed,
                report.errors,
                " (more waiting)" if report.more else "",
            )
        return report

    async def _unfinished_ids(self) -> list[uuid.UUID]:
        now = utcnow()
        async with self.session_factory() as session:
            return await TransferRepository(session).unfinished_ids(
                changed_before=now
                - timedelta(seconds=self.settings.transfer_sweep_min_age_seconds),
                created_after=now - SYNC_WINDOW,
                limit=self.settings.transfer_sweep_batch_size,
            )

    async def _check(self, transfer_id: uuid.UUID) -> bool:
        """Check one transfer in its own transaction. True if anything changed."""
        async with self.session_factory() as session:
            try:
                before = await _state(session, transfer_id)
                try:
                    await self._service(session).recheck(transfer_id)
                except ConflictError:
                    # Finished in the meantime (by the app or a webhook).
                    await session.rollback()
                    return False
                after = await _state(session, transfer_id)
                await session.commit()
            except Exception:
                await session.rollback()
                raise
        if after != before:
            logger.info("Transfer %s: %s -> %s", transfer_id, before, after)
        return after != before

    def _service(self, session: AsyncSession) -> TransferService:
        payments = PaymentService(
            payments=PaymentRepository(session),
            cards=CardRepository(session),
            gateway=self.gateway,
            settings=self.settings,
        )
        return TransferService(
            transfers=TransferRepository(session),
            payments=payments,
            payment_rows=PaymentRepository(session),
            provider=self.provider,
            cipher=self.cipher,
            settings=self.settings,
        )


async def _state(session: AsyncSession, transfer_id: uuid.UUID) -> str:
    """The transfer's status and its payment's, for the log."""
    transfer = await session.get(BeneficiaryTransfer, transfer_id)
    if transfer is None:  # pragma: no cover  (transfers are never deleted)
        return "missing"
    payment = await session.get(Payment, transfer.payment_id)
    status = str(transfer.status)
    if transfer.failure_code:
        status += f": {transfer.failure_code}"
    if payment is None:  # pragma: no cover  (foreign key)
        return status
    refund = f", refund {payment.refund_status}" if payment.refund_status else ""
    return f"{status} (payment {payment.status}{refund})"
