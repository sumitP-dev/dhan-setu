import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import ScalarSelect, Select, and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.common.enums import (
    SupportHandler,
    SupportSender,
    SupportTicketStatus,
    UserRole,
    UserStatus,
)
from app.modules.admin.models import AdminAuditLog
from app.modules.bbps.models import BillPayment
from app.modules.payments.models import Payment
from app.modules.support.models import SupportMessage, SupportTicket
from app.modules.users.models import User

Side = Literal["customer", "admin"]


@dataclass(frozen=True, slots=True)
class TicketRow:
    ticket: SupportTicket
    last_message: str | None
    unread_count: int


@dataclass(frozen=True, slots=True)
class AdminTicketRow:
    ticket: SupportTicket
    customer: User
    assigned_admin: User | None
    last_message: str | None
    unread_count: int


def _unread_count(side: Side) -> ScalarSelect[int]:
    """Messages in the ticket from the other side, after the last one this side has seen."""
    if side == "customer":
        seen, from_other_side = (
            SupportTicket.customer_read_seq,
            SupportMessage.sender != SupportSender.CUSTOMER,
        )
    else:
        seen, from_other_side = (
            SupportTicket.admin_read_seq,
            SupportMessage.sender == SupportSender.CUSTOMER,
        )
    return (
        select(func.count())
        .select_from(SupportMessage)
        .where(
            SupportMessage.ticket_id == SupportTicket.id,
            SupportMessage.seq > seen,
            from_other_side,
        )
        .correlate(SupportTicket)
        .scalar_subquery()
    )


_last_message = aliased(SupportMessage)


def _with_last_message[*Ts](query: Select[*Ts]) -> Select[*Ts]:
    return query.outerjoin(
        _last_message,
        and_(
            _last_message.ticket_id == SupportTicket.id,
            _last_message.seq == SupportTicket.message_count,
        ),
    )


class SupportRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ---- Tickets

    def add_ticket(self, ticket: SupportTicket) -> None:
        self._session.add(ticket)

    async def flush(self) -> None:
        await self._session.flush()

    async def get(
        self,
        ticket_id: uuid.UUID,
        *,
        user_id: uuid.UUID | None = None,
        for_update: bool = False,
    ) -> SupportTicket | None:
        """user_id: only that customer's ticket. for_update: one message at a time, so
        message numbers never clash."""
        query = select(SupportTicket).where(SupportTicket.id == ticket_id)
        if user_id is not None:
            query = query.where(SupportTicket.user_id == user_id)
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        return await self._session.scalar(query)

    async def count_open_for_user(self, user_id: uuid.UUID) -> int:
        count = await self._session.scalar(
            select(func.count())
            .select_from(SupportTicket)
            .where(
                SupportTicket.user_id == user_id,
                SupportTicket.status != SupportTicketStatus.RESOLVED,
            )
        )
        return count or 0

    async def ticket_row(self, ticket: SupportTicket, side: Side) -> TicketRow:
        query = _with_last_message(
            select(_last_message.body, _unread_count(side)).select_from(SupportTicket)
        ).where(SupportTicket.id == ticket.id)
        last_message, unread = (await self._session.execute(query)).one()
        return TicketRow(ticket, last_message, unread)

    async def list_for_user(
        self, user_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[list[TicketRow], int]:
        query = _with_last_message(
            select(SupportTicket, _last_message.body, _unread_count("customer"))
        ).where(SupportTicket.user_id == user_id)
        rows = await self._session.execute(
            query.order_by(SupportTicket.last_message_at.desc(), SupportTicket.id)
            .limit(limit)
            .offset(offset)
        )
        total = await self._session.scalar(
            select(func.count()).select_from(SupportTicket).where(SupportTicket.user_id == user_id)
        )
        return [TicketRow(t, body, unread) for t, body, unread in rows], total or 0

    async def count_unread_tickets(self, user_id: uuid.UUID) -> int:
        count = await self._session.scalar(
            select(func.count())
            .select_from(SupportTicket)
            .where(SupportTicket.user_id == user_id, _unread_count("customer") > 0)
        )
        return count or 0

    async def list_for_admin(
        self,
        *,
        status: SupportTicketStatus | None,
        handler: SupportHandler | None,
        assigned_admin_id: uuid.UUID | None,
        unassigned: bool,
        search: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[AdminTicketRow], int]:
        customer = aliased(User)
        assignee = aliased(User)
        conditions = []
        if status is not None:
            conditions.append(SupportTicket.status == status)
        if handler is not None:
            conditions.append(SupportTicket.handler == handler)
        if assigned_admin_id is not None:
            conditions.append(SupportTicket.assigned_admin_id == assigned_admin_id)
        if unassigned:
            conditions.append(SupportTicket.assigned_admin_id.is_(None))
        if search:
            pattern = f"%{search.lower()}%"
            conditions.append(
                or_(
                    func.lower(SupportTicket.subject).like(pattern),
                    func.lower(customer.full_name).like(pattern),
                    func.lower(customer.email).like(pattern),
                    customer.phone.like(f"%{search}%"),
                )
            )
        query = (
            _with_last_message(
                select(
                    SupportTicket,
                    customer,
                    assignee,
                    _last_message.body,
                    _unread_count("admin"),
                ).join(customer, customer.id == SupportTicket.user_id)
            )
            .outerjoin(assignee, assignee.id == SupportTicket.assigned_admin_id)
            .where(*conditions)
        )
        rows = await self._session.execute(
            query.order_by(SupportTicket.last_message_at.desc(), SupportTicket.id)
            .limit(limit)
            .offset(offset)
        )
        total = await self._session.scalar(
            select(func.count())
            .select_from(SupportTicket)
            .join(customer, customer.id == SupportTicket.user_id)
            .where(*conditions)
        )
        items = [
            AdminTicketRow(ticket, cust, assigned, body, unread)
            for ticket, cust, assigned, body, unread in rows
        ]
        return items, total or 0

    async def admin_counts(self, admin_id: uuid.UUID) -> tuple[int, int, int]:
        """(open with a person, of those unassigned, mine with unread customer messages)"""
        human_open = and_(
            SupportTicket.status == SupportTicketStatus.OPEN,
            SupportTicket.handler == SupportHandler.HUMAN,
        )
        open_count = await self._session.scalar(
            select(func.count()).select_from(SupportTicket).where(human_open)
        )
        unassigned = await self._session.scalar(
            select(func.count())
            .select_from(SupportTicket)
            .where(human_open, SupportTicket.assigned_admin_id.is_(None))
        )
        mine_unread = await self._session.scalar(
            select(func.count())
            .select_from(SupportTicket)
            .where(SupportTicket.assigned_admin_id == admin_id, _unread_count("admin") > 0)
        )
        return open_count or 0, unassigned or 0, mine_unread or 0

    # ---- Messages

    async def add_message(self, message: SupportMessage) -> bool:
        """False if the chat already has a message with this client_message_id."""
        try:
            async with self._session.begin_nested():
                self._session.add(message)
        except IntegrityError:
            return False
        return True

    async def get_message_by_client_id(
        self, ticket_id: uuid.UUID, client_message_id: str
    ) -> SupportMessage | None:
        return await self._session.scalar(
            select(SupportMessage).where(
                SupportMessage.ticket_id == ticket_id,
                SupportMessage.client_message_id == client_message_id,
            )
        )

    async def get_first_message_by_client_id(
        self, user_id: uuid.UUID, client_message_id: str
    ) -> tuple[SupportTicket, SupportMessage] | None:
        """The customer's chat that a retried "start chat" already made, if any."""
        row = (
            await self._session.execute(
                select(SupportTicket, SupportMessage)
                .join(SupportMessage, SupportMessage.ticket_id == SupportTicket.id)
                .where(
                    SupportTicket.user_id == user_id,
                    SupportMessage.seq == 1,
                    SupportMessage.client_message_id == client_message_id,
                )
                .limit(1)
            )
        ).first()
        return (row[0], row[1]) if row else None

    async def list_messages(
        self, ticket_id: uuid.UUID, *, after_seq: int, limit: int
    ) -> Sequence[SupportMessage]:
        rows = await self._session.scalars(
            select(SupportMessage)
            .where(SupportMessage.ticket_id == ticket_id, SupportMessage.seq > after_seq)
            .order_by(SupportMessage.seq)
            .limit(limit)
        )
        return rows.all()

    async def count_customer_messages_since(self, user_id: uuid.UUID, since: datetime) -> int:
        count = await self._session.scalar(
            select(func.count())
            .select_from(SupportMessage)
            .where(
                SupportMessage.sender_user_id == user_id,
                SupportMessage.sender == SupportSender.CUSTOMER,
                SupportMessage.created_at >= since,
            )
        )
        return count or 0

    # ---- Related records

    async def get_payment(
        self, payment_id: uuid.UUID, *, user_id: uuid.UUID | None = None
    ) -> Payment | None:
        query = select(Payment).where(Payment.id == payment_id)
        if user_id is not None:
            query = query.where(Payment.user_id == user_id)
        return await self._session.scalar(query)

    async def get_bill_payment_for(self, payment_id: uuid.UUID) -> BillPayment | None:
        return await self._session.scalar(
            select(BillPayment).where(BillPayment.payment_id == payment_id)
        )

    async def get_users(self, user_ids: set[uuid.UUID]) -> dict[uuid.UUID, User]:
        if not user_ids:
            return {}
        rows = await self._session.scalars(select(User).where(User.id.in_(user_ids)))
        return {user.id: user for user in rows}

    async def get_active_admin(self, user_id: uuid.UUID) -> User | None:
        return await self._session.scalar(
            select(User).where(
                User.id == user_id,
                User.role == UserRole.ADMIN,
                User.status == UserStatus.ACTIVE,
            )
        )

    async def list_active_admins(self) -> Sequence[User]:
        rows = await self._session.scalars(
            select(User)
            .where(User.role == UserRole.ADMIN, User.status == UserStatus.ACTIVE)
            .order_by(User.full_name, User.id)
        )
        return rows.all()

    # ---- Admin audit

    def add_audit(self, log: AdminAuditLog) -> None:
        self._session.add(log)

    # ---- AI assistant

    async def assistant_work(
        self, *, changed_before: datetime, limit: int
    ) -> list[tuple[uuid.UUID, bool, datetime]]:
        """Chats the assistant handles with a reply open, or a customer message it hasn't
        read, untouched since changed_before: (id, reply open, updated_at)."""
        unread = (
            select(SupportMessage.id)
            .where(
                SupportMessage.ticket_id == SupportTicket.id,
                SupportMessage.seq > SupportTicket.ai_seen_seq,
                SupportMessage.sender == SupportSender.CUSTOMER,
            )
            .correlate(SupportTicket)
            .exists()
        )
        rows = await self._session.execute(
            select(SupportTicket.id, SupportTicket.ai_turn_open, SupportTicket.updated_at)
            .where(
                SupportTicket.handler == SupportHandler.AI,
                SupportTicket.updated_at < changed_before,
                or_(SupportTicket.ai_turn_open.is_(True), unread),
            )
            .order_by(SupportTicket.updated_at)
            .limit(limit)
        )
        return [(row[0], row[1], row[2]) for row in rows]
