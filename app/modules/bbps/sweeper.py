"""Background follow-up of bill payments nobody is watching.

Every few minutes this does for each unfinished bill payment what an admin's
"Check now" does (BbpsService.recheck): asks the gateway about its payment, asks the
provider whether the biller was paid (paying it if the biller was never reached), and
carries on with a refund that didn't go through. recheck never pays or refunds twice,
and takes the same row locks as the app, webhooks and admins, so running at the same
time as any of them is safe.

Each bill payment gets its own transaction: one that fails is logged and left for the
next run, and the rest go ahead.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.enums import BillPaymentStatus
from app.common.exceptions import ConflictError
from app.core.config import Settings
from app.core.database import utcnow
from app.modules.bbps.models import BillPayment
from app.modules.bbps.provider import BbpsProvider
from app.modules.bbps.repository import BbpsRepository
from app.modules.bbps.service import BbpsService
from app.modules.cards.repository import CardRepository
from app.modules.payments.gateway import PaymentGateway
from app.modules.payments.models import Payment
from app.modules.payments.repository import PaymentRepository
from app.modules.payments.service import SYNC_WINDOW, PaymentService

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class SweepReport:
    checked: int = 0
    changed: int = 0
    errors: int = 0
    # The batch was full: more may be waiting for the next run.
    more: bool = False


@dataclass(frozen=True, slots=True)
class BillPaymentSweeper:
    session_factory: async_sessionmaker[AsyncSession]
    gateway: PaymentGateway
    provider: BbpsProvider
    settings: Settings

    async def run(self) -> None:
        """One run, for run_periodically."""
        await self.sweep()

    async def sweep(self) -> SweepReport:
        report = SweepReport()
        ids = await self._unfinished_ids()
        report.more = len(ids) == self.settings.bill_sweep_batch_size
        for bill_payment_id in ids:
            report.checked += 1
            try:
                if await self._check(bill_payment_id):
                    report.changed += 1
            except Exception:
                report.errors += 1
                logger.exception("Background check of bill payment %s failed", bill_payment_id)
        if report.checked:
            logger.info(
                "Bill payment sweep: %d checked, %d changed, %d failed%s",
                report.checked,
                report.changed,
                report.errors,
                " (more waiting)" if report.more else "",
            )
        return report

    async def _unfinished_ids(self) -> list[uuid.UUID]:
        now = utcnow()
        async with self.session_factory() as session:
            return await BbpsRepository(session).unfinished_ids(
                changed_before=now - timedelta(seconds=self.settings.bill_sweep_min_age_seconds),
                created_after=now - SYNC_WINDOW,
                limit=self.settings.bill_sweep_batch_size,
            )

    async def _check(self, bill_payment_id: uuid.UUID) -> bool:
        """Check one bill payment in its own transaction. True if anything changed."""
        async with self.session_factory() as session:
            try:
                before = await _state(session, bill_payment_id)
                try:
                    await self._service(session).recheck(bill_payment_id)
                except ConflictError:
                    # Finished in the meantime (by the app, a webhook or an admin).
                    await session.rollback()
                    return False
                after = await _state(session, bill_payment_id)
                await session.commit()
            except Exception:
                await session.rollback()
                raise
        if after != before:
            logger.info("Bill payment %s: %s -> %s", bill_payment_id, before, after)
        return after != before

    def _service(self, session: AsyncSession) -> BbpsService:
        payments = PaymentService(
            payments=PaymentRepository(session),
            cards=CardRepository(session),
            gateway=self.gateway,
            settings=self.settings,
        )
        return BbpsService(
            bills=BbpsRepository(session),
            payments=payments,
            payment_rows=PaymentRepository(session),
            provider=self.provider,
            settings=self.settings,
        )


async def _state(session: AsyncSession, bill_payment_id: uuid.UUID) -> str:
    """The bill payment's status and its payment's, for the log, e.g.
    "processing (payment success)"."""
    bill_payment = await session.get(BillPayment, bill_payment_id)
    if bill_payment is None:  # pragma: no cover  (bill payments are never deleted)
        return "missing"
    payment = await session.get(Payment, bill_payment.payment_id)
    status = str(bill_payment.status)
    if bill_payment.status == BillPaymentStatus.FAILED and bill_payment.failure_code:
        status += f": {bill_payment.failure_code}"
    if payment is None:  # pragma: no cover  (foreign key)
        return status
    refund = f", refund {payment.refund_status}" if payment.refund_status else ""
    return f"{status} (payment {payment.status}{refund})"
