"""Customer support chats: customers write from the app, admins answer from the portal.

Messages are numbered per chat (seq 1, 2, 3...), so the app and the portal poll for
"messages after N". Card numbers are masked before anything is stored.
"""

import logging
import uuid
from datetime import timedelta
from typing import Literal

from app.common.enums import SupportHandler, SupportSender, SupportTicketStatus
from app.common.exceptions import ConflictError, NotFoundError, TooManyRequestsError
from app.core.config import Settings
from app.core.database import utcnow
from app.modules.admin.models import AdminAuditLog
from app.modules.support.masking import mask_card_numbers
from app.modules.support.models import SupportMessage, SupportTicket
from app.modules.support.repository import AdminTicketRow, SupportRepository, TicketRow
from app.modules.support.schemas import (
    AdminSupportCustomer,
    AdminSupportMessageList,
    AdminSupportMessageRead,
    AdminSupportPerson,
    AdminSupportSummary,
    AdminSupportTicketDetail,
    AdminSupportTicketItem,
    AdminSupportTicketPage,
    CustomerSender,
    SupportBillSummary,
    SupportMessageCreate,
    SupportMessageList,
    SupportMessageRead,
    SupportPaymentSummary,
    SupportSummary,
    SupportTicketCreate,
    SupportTicketCreated,
    SupportTicketPage,
    SupportTicketRead,
)
from app.modules.users.models import User

logger = logging.getLogger(__name__)

PREVIEW_LENGTH = 120
SUBJECT_FROM_MESSAGE_LENGTH = 60

RESOLVED_BY_SUPPORT = "Support marked this chat as resolved. Reply here if you still need help."
RESOLVED_BY_CUSTOMER = "You closed this chat. Reply here if you need more help."
HANDED_OVER = "I've passed this chat to our support team. Someone will reply here soon."

# Why a chat went from the AI assistant to a person (support_tickets.handover_reason).
HANDOVER_REASONS = frozenset(
    {
        "customer_asked",  # the customer asked for a person
        "refund_or_dispute",
        "fraud_or_security",
        "account_change",
        "unsure",  # the assistant couldn't help
        "other",
        "turn_limit",  # SUPPORT_AI_MAX_TURNS reached
        "assistant_unavailable",  # the assistant failed, timed out or hit its budget
        "assistant_declined",  # the model declined to answer
        "taken_over",  # an admin replied while the assistant had the chat
    }
)

_CUSTOMER_SENDER: dict[SupportSender, CustomerSender] = {
    SupportSender.CUSTOMER: "customer",
    SupportSender.AGENT: "support",
    SupportSender.AI: "assistant",
    SupportSender.SYSTEM: "system",
}


class TicketNotFoundError(NotFoundError):
    code = "support_ticket_not_found"
    message = "Support chat not found"


class SupportService:
    def __init__(self, repository: SupportRepository, settings: Settings) -> None:
        self._repository = repository
        self._settings = settings

    # ---- Customer

    async def create_ticket(
        self, user: User, data: SupportTicketCreate
    ) -> tuple[SupportTicketCreated, bool]:
        """Returns the chat, and whether it's new (a retry with the same first
        client_message_id gets the chat it already made, not a second one)."""
        if data.client_message_id is not None:
            existing = await self._repository.get_first_message_by_client_id(
                user.id, data.client_message_id
            )
            if existing is not None:
                ticket, first = existing
                return SupportTicketCreated(
                    ticket=await self._customer_ticket(
                        await self._repository.ticket_row(ticket, "customer")
                    ),
                    messages=[_customer_message(first)],
                ), False
        open_count = await self._repository.count_open_for_user(user.id)
        if open_count >= self._settings.support_max_open_tickets:
            raise ConflictError(
                "You have too many open chats. Continue one of them, or close one first.",
                code="too_many_open_tickets",
            )
        await self._ensure_can_send(user)
        if data.payment_id is not None:
            payment = await self._repository.get_payment(data.payment_id, user_id=user.id)
            if payment is None:
                raise NotFoundError("Payment not found", code="payment_not_found")

        body = mask_card_numbers(data.message)
        ticket = SupportTicket(
            user_id=user.id,
            subject=mask_card_numbers(data.subject) if data.subject else _subject_from(body),
            category=data.category,
            status=SupportTicketStatus.OPEN,
            # The AI assistant answers first when it's set up; otherwise a person does.
            handler=SupportHandler.AI
            if self._settings.support_ai_enabled
            else SupportHandler.HUMAN,
            payment_id=data.payment_id,
            message_count=0,
            customer_read_seq=0,
            admin_read_seq=0,
            last_message_at=utcnow(),
        )
        self._repository.add_ticket(ticket)
        await self._repository.flush()
        message = await self._append(
            ticket,
            SupportSender.CUSTOMER,
            body,
            sender_user_id=user.id,
            client_message_id=data.client_message_id,
        )
        logger.info("Support chat %s started by %s", ticket.id, user.id)
        return SupportTicketCreated(
            ticket=await self._customer_ticket(
                await self._repository.ticket_row(ticket, "customer")
            ),
            messages=[_customer_message(message)],
        ), True

    async def tickets(self, user: User, *, limit: int, offset: int) -> SupportTicketPage:
        rows, total = await self._repository.list_for_user(user.id, limit=limit, offset=offset)
        return SupportTicketPage(
            items=[await self._customer_ticket(row) for row in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def ticket(self, user: User, ticket_id: uuid.UUID) -> SupportTicketRead:
        ticket = await self._customer_owned(user, ticket_id)
        return await self._customer_ticket(await self._repository.ticket_row(ticket, "customer"))

    async def messages(
        self, user: User, ticket_id: uuid.UUID, *, after_seq: int, limit: int
    ) -> SupportMessageList:
        ticket = await self._customer_owned(user, ticket_id)
        items = await self._repository.list_messages(ticket.id, after_seq=after_seq, limit=limit)
        return SupportMessageList(
            items=[_customer_message(m) for m in items],
            latest_seq=ticket.message_count,
            ticket_status=ticket.status,
        )

    async def send(
        self, user: User, ticket_id: uuid.UUID, data: SupportMessageCreate
    ) -> tuple[SupportMessageRead, bool]:
        """Returns the message, and whether the AI assistant should answer it."""
        ticket = await self._customer_owned(user, ticket_id, for_update=True)
        if data.client_message_id is not None:
            existing = await self._repository.get_message_by_client_id(
                ticket.id, data.client_message_id
            )
            if existing is not None:
                return _customer_message(existing), False
        await self._ensure_can_send(user)
        message = await self._append(
            ticket,
            SupportSender.CUSTOMER,
            mask_card_numbers(data.body),
            sender_user_id=user.id,
            client_message_id=data.client_message_id,
        )
        return _customer_message(message), ticket.handler is SupportHandler.AI

    async def ask_for_person(self, user: User, ticket_id: uuid.UUID) -> SupportTicketRead:
        """The customer's "Talk to a person" button."""
        ticket = await self._customer_owned(user, ticket_id, for_update=True)
        if ticket.handler is SupportHandler.AI:
            await self._hand_over(ticket, "customer_asked")
        return await self._customer_ticket(await self._repository.ticket_row(ticket, "customer"))

    async def mark_read(self, user: User, ticket_id: uuid.UUID, seq: int) -> None:
        ticket = await self._customer_owned(user, ticket_id, for_update=True)
        ticket.customer_read_seq = max(ticket.customer_read_seq, min(seq, ticket.message_count))

    async def resolve(self, user: User, ticket_id: uuid.UUID) -> SupportTicketRead:
        """The customer closes the chat. Writing again opens it."""
        ticket = await self._customer_owned(user, ticket_id, for_update=True)
        if ticket.status is not SupportTicketStatus.RESOLVED:
            ticket.status = SupportTicketStatus.RESOLVED
            ticket.resolved_at = utcnow()
            await self._append(ticket, SupportSender.SYSTEM, RESOLVED_BY_CUSTOMER)
        return await self._customer_ticket(await self._repository.ticket_row(ticket, "customer"))

    async def summary(self, user: User) -> SupportSummary:
        return SupportSummary(unread_tickets=await self._repository.count_unread_tickets(user.id))

    # ---- Admin

    async def admin_tickets(
        self,
        admin: User,
        *,
        status: SupportTicketStatus | None,
        handler: SupportHandler | None,
        assigned: Literal["any", "me", "unassigned"],
        search: str | None,
        limit: int,
        offset: int,
    ) -> AdminSupportTicketPage:
        rows, total = await self._repository.list_for_admin(
            status=status,
            handler=handler,
            assigned_admin_id=admin.id if assigned == "me" else None,
            unassigned=assigned == "unassigned",
            search=search,
            limit=limit,
            offset=offset,
        )
        if search:
            await self._audit(admin, "search_support", detail=search)
        return AdminSupportTicketPage(
            items=[_admin_item(row) for row in rows], total=total, limit=limit, offset=offset
        )

    async def admin_ticket(
        self, admin: User, ticket_id: uuid.UUID, *, audit: bool = True
    ) -> AdminSupportTicketDetail:
        ticket = await self._ticket(ticket_id)
        if audit:
            await self._audit(admin, "view_support_ticket", ticket=ticket)
        return await self._admin_detail(ticket)

    async def admin_messages(
        self, ticket_id: uuid.UUID, *, after_seq: int, limit: int
    ) -> AdminSupportMessageList:
        ticket = await self._ticket(ticket_id)
        items = await self._repository.list_messages(ticket.id, after_seq=after_seq, limit=limit)
        authors = await self._repository.get_users(
            {m.sender_user_id for m in items if m.sender_user_id is not None}
        )
        return AdminSupportMessageList(
            items=[
                AdminSupportMessageRead(
                    seq=m.seq,
                    sender=m.sender,
                    author=_person(authors[m.sender_user_id]) if m.sender_user_id else None,
                    body=m.body,
                    created_at=m.created_at,
                )
                for m in items
            ],
            latest_seq=ticket.message_count,
            ticket_status=ticket.status,
            handler=ticket.handler,
        )

    async def admin_reply(
        self, admin: User, ticket_id: uuid.UUID, data: SupportMessageCreate
    ) -> AdminSupportMessageRead:
        """An admin answers. Takes the chat over from the AI assistant, and picks it up
        if nobody has."""
        ticket = await self._ticket(ticket_id, for_update=True)
        if data.client_message_id is not None:
            existing = await self._repository.get_message_by_client_id(
                ticket.id, data.client_message_id
            )
            if existing is not None:
                return _admin_message(existing, admin)
        if ticket.assigned_admin_id is None:
            ticket.assigned_admin_id = admin.id
        if ticket.handler is SupportHandler.AI:
            ticket.handler = SupportHandler.HUMAN
            ticket.handover_reason = ticket.handover_reason or "taken_over"
            ticket.ai_turn_open = False
        message = await self._append(
            ticket,
            SupportSender.AGENT,
            mask_card_numbers(data.body),
            sender_user_id=admin.id,
            client_message_id=data.client_message_id,
        )
        await self._audit(admin, "reply_support_ticket", ticket=ticket)
        return _admin_message(message, admin)

    async def assign(
        self, admin: User, ticket_id: uuid.UUID, admin_id: uuid.UUID | None
    ) -> AdminSupportTicketDetail:
        ticket = await self._ticket(ticket_id, for_update=True)
        if admin_id is not None and await self._repository.get_active_admin(admin_id) is None:
            raise NotFoundError("Admin not found", code="admin_not_found")
        ticket.assigned_admin_id = admin_id
        await self._audit(
            admin, "assign_support_ticket", ticket=ticket, detail=f"{ticket.id} -> {admin_id}"
        )
        return await self._admin_detail(ticket)

    async def set_status(
        self, admin: User, ticket_id: uuid.UUID, status: SupportTicketStatus
    ) -> AdminSupportTicketDetail:
        ticket = await self._ticket(ticket_id, for_update=True)
        if ticket.status is not status:
            ticket.status = status
            if status is SupportTicketStatus.RESOLVED:
                ticket.resolved_at = utcnow()
                await self._append(ticket, SupportSender.SYSTEM, RESOLVED_BY_SUPPORT)
            else:
                ticket.resolved_at = None
            await self._audit(
                admin, "set_support_status", ticket=ticket, detail=f"{ticket.id} -> {status}"
            )
        return await self._admin_detail(ticket)

    async def admin_mark_read(self, ticket_id: uuid.UUID, seq: int) -> None:
        ticket = await self._ticket(ticket_id, for_update=True)
        ticket.admin_read_seq = max(ticket.admin_read_seq, min(seq, ticket.message_count))

    async def admin_people(self) -> list[AdminSupportPerson]:
        """Active admins, to assign chats to."""
        return [_person(user) for user in await self._repository.list_active_admins()]

    async def admin_summary(self, admin: User) -> AdminSupportSummary:
        open_count, unassigned, mine_unread = await self._repository.admin_counts(admin.id)
        return AdminSupportSummary(open=open_count, unassigned=unassigned, mine_unread=mine_unread)

    # ---- AI assistant (called by the assistant runner, outside any request)

    async def assistant_ticket(
        self, ticket_id: uuid.UUID, *, for_update: bool = False
    ) -> SupportTicket:
        return await self._ticket(ticket_id, for_update=for_update)

    async def assistant_pending(self, ticket: SupportTicket) -> list[SupportMessage]:
        """Customer messages the assistant hasn't read yet."""
        items = await self._repository.list_messages(
            ticket.id, after_seq=ticket.ai_seen_seq, limit=200
        )
        return [m for m in items if m.sender is SupportSender.CUSTOMER]

    async def begin_assistant_turn(
        self, ticket_id: uuid.UUID, *, session_id: str, read_up_to: int
    ) -> bool:
        """Mark a reply as started. False if a person has the chat by now."""
        ticket = await self._ticket(ticket_id, for_update=True)
        if ticket.handler is not SupportHandler.AI:
            return False
        ticket.ai_session_id = session_id
        ticket.ai_seen_seq = max(ticket.ai_seen_seq, read_up_to)
        ticket.ai_turn_open = True
        ticket.ai_turns += 1
        await self._repository.flush()
        return True

    async def add_assistant_message(self, ticket_id: uuid.UUID, text: str, event_id: str) -> bool:
        """Store a reply once (event_id keeps a replayed event from adding it twice).
        False if a person has taken the chat over: the reply is dropped."""
        ticket = await self._ticket(ticket_id, for_update=True)
        if ticket.handler is not SupportHandler.AI:
            return False
        if await self._repository.get_message_by_client_id(ticket.id, event_id) is not None:
            return True
        # ai_seen_seq stays: a customer message sent meanwhile is still unread.
        await self._append(
            ticket, SupportSender.AI, mask_card_numbers(text.strip()), client_message_id=event_id
        )
        return True

    async def end_assistant_turn(self, ticket_id: uuid.UUID) -> None:
        ticket = await self._ticket(ticket_id, for_update=True)
        ticket.ai_turn_open = False
        await self._repository.flush()

    async def hand_over(
        self, ticket_id: uuid.UUID, reason: str, *, note: str | None = None
    ) -> bool:
        """Give the chat to a person. False if it already has one."""
        ticket = await self._ticket(ticket_id, for_update=True)
        if ticket.handler is not SupportHandler.AI:
            return False
        if note:
            ticket.handover_note = mask_card_numbers(note.strip())[:1000]
        await self._hand_over(ticket, reason)
        return True

    # ---- Internals

    async def _hand_over(self, ticket: SupportTicket, reason: str) -> None:
        ticket.handler = SupportHandler.HUMAN
        ticket.handover_reason = reason if reason in HANDOVER_REASONS else "other"
        ticket.ai_turn_open = False
        await self._append(ticket, SupportSender.SYSTEM, HANDED_OVER)
        # A person needs to answer now.
        ticket.status = SupportTicketStatus.OPEN
        ticket.resolved_at = None
        logger.info("Support chat %s handed to a person: %s", ticket.id, ticket.handover_reason)

    async def _append(
        self,
        ticket: SupportTicket,
        sender: SupportSender,
        body: str,
        *,
        sender_user_id: uuid.UUID | None = None,
        client_message_id: str | None = None,
    ) -> SupportMessage:
        """Add a message to a ticket locked by the caller, and update the ticket."""
        now = utcnow()
        seq = ticket.message_count + 1
        message = SupportMessage(
            ticket_id=ticket.id,
            seq=seq,
            sender=sender,
            sender_user_id=sender_user_id,
            body=body,
            client_message_id=client_message_id,
        )
        if not await self._repository.add_message(message):
            raise ConflictError("Message was just sent", code="duplicate_message")
        ticket.message_count = seq
        ticket.last_message_at = now
        if sender is SupportSender.CUSTOMER:
            # A customer writing opens the chat again.
            ticket.status = SupportTicketStatus.OPEN
            ticket.resolved_at = None
            ticket.customer_read_seq = seq
        elif sender in (SupportSender.AGENT, SupportSender.AI):
            if ticket.status is not SupportTicketStatus.RESOLVED:
                ticket.status = SupportTicketStatus.WAITING_ON_CUSTOMER
            if sender is SupportSender.AGENT:
                ticket.admin_read_seq = seq
        await self._repository.flush()
        return message

    async def _ensure_can_send(self, user: User) -> None:
        since = utcnow() - timedelta(minutes=1)
        sent = await self._repository.count_customer_messages_since(user.id, since)
        if sent >= self._settings.support_messages_per_minute:
            raise TooManyRequestsError(
                "You're sending messages too quickly. Wait a moment and try again.",
                code="too_many_messages",
                retry_after_seconds=60,
            )

    async def _customer_owned(
        self, user: User, ticket_id: uuid.UUID, *, for_update: bool = False
    ) -> SupportTicket:
        ticket = await self._repository.get(ticket_id, user_id=user.id, for_update=for_update)
        if ticket is None:
            raise TicketNotFoundError
        return ticket

    async def _ticket(self, ticket_id: uuid.UUID, *, for_update: bool = False) -> SupportTicket:
        ticket = await self._repository.get(ticket_id, for_update=for_update)
        if ticket is None:
            raise TicketNotFoundError
        return ticket

    async def _payment_summary(self, payment_id: uuid.UUID | None) -> SupportPaymentSummary | None:
        if payment_id is None:
            return None
        payment = await self._repository.get_payment(payment_id)
        if payment is None:
            return None
        bill = await self._repository.get_bill_payment_for(payment.id)
        return SupportPaymentSummary(
            id=payment.id,
            amount_paise=payment.amount_paise,
            status=payment.status,
            method=payment.method,
            description=payment.description,
            created_at=payment.created_at,
            bill=SupportBillSummary(
                id=bill.id, biller_name=bill.biller_name, category=bill.category, status=bill.status
            )
            if bill
            else None,
        )

    async def _customer_ticket(self, row: TicketRow) -> SupportTicketRead:
        ticket = row.ticket
        return SupportTicketRead(
            id=ticket.id,
            subject=ticket.subject,
            category=ticket.category,
            status=ticket.status,
            handler=ticket.handler,
            payment=await self._payment_summary(ticket.payment_id),
            message_count=ticket.message_count,
            unread_count=row.unread_count,
            last_message_preview=_preview(row.last_message),
            last_message_at=ticket.last_message_at,
            created_at=ticket.created_at,
            resolved_at=ticket.resolved_at,
        )

    async def _admin_detail(self, ticket: SupportTicket) -> AdminSupportTicketDetail:
        row = await self._repository.ticket_row(ticket, "admin")
        people = await self._repository.get_users(
            {ticket.user_id} | ({ticket.assigned_admin_id} if ticket.assigned_admin_id else set())
        )
        item = _admin_item(
            AdminTicketRow(
                ticket=ticket,
                customer=people[ticket.user_id],
                assigned_admin=people.get(ticket.assigned_admin_id)
                if ticket.assigned_admin_id
                else None,
                last_message=row.last_message,
                unread_count=row.unread_count,
            )
        )
        return AdminSupportTicketDetail(
            **item.model_dump(),
            payment=await self._payment_summary(ticket.payment_id),
            handover_reason=ticket.handover_reason,
            handover_note=ticket.handover_note,
            resolved_at=ticket.resolved_at,
            customer_read_seq=ticket.customer_read_seq,
        )

    async def _audit(
        self,
        admin: User,
        action: str,
        *,
        ticket: SupportTicket | None = None,
        detail: str | None = None,
    ) -> None:
        if detail is None and ticket is not None:
            detail = str(ticket.id)
        self._repository.add_audit(
            AdminAuditLog(
                admin_id=admin.id,
                action=action,
                target_user_id=ticket.user_id if ticket else None,
                detail=detail[:200] if detail else None,
            )
        )
        await self._repository.flush()
        logger.info("Admin %s: %s %s", admin.id, action, ticket.id if ticket else "")


def _subject_from(body: str) -> str:
    first_line = body.strip().splitlines()[0]
    if len(first_line) <= SUBJECT_FROM_MESSAGE_LENGTH:
        return first_line
    cut = first_line[:SUBJECT_FROM_MESSAGE_LENGTH].rsplit(" ", 1)[0]
    return f"{cut}…"


def _preview(body: str | None) -> str | None:
    if body is None:
        return None
    flat = " ".join(body.split())
    return flat if len(flat) <= PREVIEW_LENGTH else f"{flat[: PREVIEW_LENGTH - 1]}…"


def _customer_message(message: SupportMessage) -> SupportMessageRead:
    return SupportMessageRead(
        seq=message.seq,
        sender=_CUSTOMER_SENDER[message.sender],
        body=message.body,
        created_at=message.created_at,
        client_message_id=message.client_message_id,
    )


def _person(user: User) -> AdminSupportPerson:
    return AdminSupportPerson(id=user.id, full_name=user.full_name)


def _admin_message(message: SupportMessage, author: User) -> AdminSupportMessageRead:
    return AdminSupportMessageRead(
        seq=message.seq,
        sender=message.sender,
        author=_person(author),
        body=message.body,
        created_at=message.created_at,
    )


def _admin_item(row: AdminTicketRow) -> AdminSupportTicketItem:
    ticket, customer = row.ticket, row.customer
    return AdminSupportTicketItem(
        id=ticket.id,
        subject=ticket.subject,
        category=ticket.category,
        status=ticket.status,
        handler=ticket.handler,
        customer=AdminSupportCustomer(
            id=customer.id, full_name=customer.full_name, email=customer.email, phone=customer.phone
        ),
        assigned_admin=_person(row.assigned_admin) if row.assigned_admin else None,
        payment_id=ticket.payment_id,
        message_count=ticket.message_count,
        unread_count=row.unread_count,
        last_message_preview=_preview(row.last_message),
        last_message_at=ticket.last_message_at,
        created_at=ticket.created_at,
    )
