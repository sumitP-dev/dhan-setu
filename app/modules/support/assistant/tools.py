"""The assistant's tools, run by this backend. Each works only on the payment the chat is
linked to; the assistant can't name another payment."""

import json
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exceptions import ConflictError
from app.core.config import Settings
from app.modules.bbps.provider import BbpsProvider
from app.modules.bbps.repository import BbpsRepository
from app.modules.bbps.service import BILL_FAILURE_MESSAGES, BbpsService
from app.modules.cards.repository import CardRepository
from app.modules.payments.gateway import PaymentGateway
from app.modules.payments.repository import PaymentRepository
from app.modules.payments.service import PAYMENT_FAILURE_MESSAGES, PaymentService
from app.modules.support.models import SupportTicket
from app.modules.users.models import User


class ToolError(Exception):
    """Told to the assistant as an error result."""


def _rupees(paise: int) -> str:
    return f"₹{paise / 100:,.2f}"


class SupportTools:
    def __init__(
        self,
        session: AsyncSession,
        *,
        gateway: PaymentGateway,
        bbps_provider: BbpsProvider,
        settings: Settings,
    ) -> None:
        self._session = session
        payment_rows = PaymentRepository(session)
        self._payments = PaymentService(
            payments=payment_rows,
            cards=CardRepository(session),
            gateway=gateway,
            settings=settings,
        )
        self._bills = BbpsService(
            bills=BbpsRepository(session),
            payments=self._payments,
            payment_rows=payment_rows,
            provider=bbps_provider,
            settings=settings,
        )
        self._bill_rows = BbpsRepository(session)

    async def payment_status(self, ticket: SupportTicket) -> str:
        user, payment_id = await self._linked(ticket)
        result = await self._payments.get_payment(user, payment_id)  # checks the gateway
        payment = result.payment
        details: dict[str, Any] = {
            "amount": _rupees(payment.amount_paise),
            "status": payment.status,
            "method": payment.method,
            "created_at": payment.created_at.isoformat(timespec="minutes"),
            "description": payment.description,
        }
        if payment.failure_code:
            details["failure"] = PAYMENT_FAILURE_MESSAGES.get(
                payment.failure_code, payment.failure_code
            )
        if payment.refund_status:
            details["refund_status"] = payment.refund_status
        if result.card is not None:
            details["card"] = f"{result.card.network} ending {result.card.last4}"
        bill = await self._bill_rows.get_by_payment_id(payment.id)
        if bill is not None:
            details["bill"] = self._bill_details(bill)
        return json.dumps(details, ensure_ascii=False, default=str)

    async def recheck_bill(self, ticket: SupportTicket) -> str:
        _, payment_id = await self._linked(ticket)
        bill = await self._bill_rows.get_by_payment_id(payment_id)
        if bill is None:
            raise ToolError("The linked payment didn't pay a bill.")
        try:
            await self._bills.recheck(bill.id)
            note = "Checked again with the gateway and the biller."
        except ConflictError:
            note = "Nothing to check: this bill payment is already finished."
        await self._session.refresh(bill)
        return json.dumps(
            {"note": note, "bill": self._bill_details(bill)}, ensure_ascii=False, default=str
        )

    async def _linked(self, ticket: SupportTicket) -> tuple[User, uuid.UUID]:
        if ticket.payment_id is None:
            raise ToolError("No payment is linked to this chat.")
        user = await self._session.get(User, ticket.user_id)
        if user is None:  # pragma: no cover  (foreign key)
            raise ToolError("Customer not found.")
        return user, ticket.payment_id

    @staticmethod
    def _bill_details(bill: Any) -> dict[str, Any]:
        details: dict[str, Any] = {
            "biller": bill.biller_name,
            "category": bill.category,
            "status": bill.status,
            "amount": _rupees(bill.amount_paise),
            "bbps_reference": bill.bbps_txn_ref,
        }
        if bill.failure_code:
            details["failure"] = BILL_FAILURE_MESSAGES.get(bill.failure_code, bill.failure_code)
        return details
