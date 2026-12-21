import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from app.common.enums import (
    BillCategory,
    BillPaymentStatus,
    PaymentMethod,
    PaymentStatus,
    SupportCategory,
    SupportHandler,
    SupportSender,
    SupportTicketStatus,
)
from app.common.schemas import RequestModel, ResponseModel

MESSAGE_MAX_LENGTH = 2000
SUBJECT_MAX_LENGTH = 120

MessageBody = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MESSAGE_MAX_LENGTH),
]
Subject = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=SUBJECT_MAX_LENGTH),
]
ClientMessageId = Annotated[
    str,
    Field(
        pattern=r"^[A-Za-z0-9_-]{8,64}$",
        description="Made by the app for each message (e.g. a UUID). Sending the same "
        "message again with it (a retry) doesn't add it twice.",
    ),
]


# ---- Requests


class SupportTicketCreate(RequestModel):
    category: SupportCategory
    # Optional: the first message's opening words are used when it's left out.
    subject: Subject | None = None
    # One of the customer's own payments (for a bill payment: its payment).
    payment_id: uuid.UUID | None = None
    message: MessageBody
    client_message_id: ClientMessageId | None = None


class SupportMessageCreate(RequestModel):
    body: MessageBody
    client_message_id: ClientMessageId | None = None


class SupportReadUpTo(RequestModel):
    seq: int = Field(ge=0, description="The last message number seen.")


class AdminSupportAssign(RequestModel):
    # null leaves the chat unassigned.
    admin_id: uuid.UUID | None


class AdminSupportStatusUpdate(RequestModel):
    status: SupportTicketStatus


# ---- Shared parts


class SupportBillSummary(ResponseModel):
    id: uuid.UUID
    biller_name: str
    category: BillCategory
    status: BillPaymentStatus


class SupportPaymentSummary(ResponseModel):
    id: uuid.UUID
    amount_paise: int
    status: PaymentStatus
    method: PaymentMethod
    description: str | None
    created_at: datetime
    # Set when the payment paid a bill.
    bill: SupportBillSummary | None


# ---- Customer views

# What the customer sees as the sender: admins appear as "support", never by name.
CustomerSender = Literal["customer", "support", "assistant", "system"]


class SupportMessageRead(ResponseModel):
    seq: int
    sender: CustomerSender
    body: str
    created_at: datetime
    client_message_id: str | None


class SupportMessageList(ResponseModel):
    items: list[SupportMessageRead]
    # The newest message number and the chat's status, so a poll also updates the header.
    latest_seq: int
    ticket_status: SupportTicketStatus


class SupportTicketRead(ResponseModel):
    id: uuid.UUID
    subject: str
    category: SupportCategory
    status: SupportTicketStatus
    handler: SupportHandler
    payment: SupportPaymentSummary | None
    message_count: int
    unread_count: int
    last_message_preview: str | None
    last_message_at: datetime
    created_at: datetime
    resolved_at: datetime | None


class SupportTicketCreated(ResponseModel):
    ticket: SupportTicketRead
    messages: list[SupportMessageRead]


class SupportTicketPage(ResponseModel):
    items: list[SupportTicketRead]
    total: int
    limit: int
    offset: int


class SupportSummary(ResponseModel):
    # Chats with replies the customer hasn't seen yet.
    unread_tickets: int


# ---- Admin views


class AdminSupportPerson(ResponseModel):
    id: uuid.UUID
    full_name: str


class AdminSupportCustomer(ResponseModel):
    id: uuid.UUID
    full_name: str
    email: str
    phone: str


class AdminSupportTicketItem(ResponseModel):
    id: uuid.UUID
    subject: str
    category: SupportCategory
    status: SupportTicketStatus
    handler: SupportHandler
    customer: AdminSupportCustomer
    assigned_admin: AdminSupportPerson | None
    payment_id: uuid.UUID | None
    message_count: int
    unread_count: int
    last_message_preview: str | None
    last_message_at: datetime
    created_at: datetime


class AdminSupportTicketDetail(AdminSupportTicketItem):
    payment: SupportPaymentSummary | None
    handover_reason: str | None
    # The AI assistant's summary for the team, when it handed the chat over.
    handover_note: str | None
    resolved_at: datetime | None
    # The last message the customer has seen.
    customer_read_seq: int


class AdminSupportTicketPage(ResponseModel):
    items: list[AdminSupportTicketItem]
    total: int
    limit: int
    offset: int


class AdminSupportMessageRead(ResponseModel):
    seq: int
    sender: SupportSender
    # The admin who wrote it (sender "agent") or the customer (sender "customer").
    author: AdminSupportPerson | None
    body: str
    created_at: datetime


class AdminSupportMessageList(ResponseModel):
    items: list[AdminSupportMessageRead]
    latest_seq: int
    ticket_status: SupportTicketStatus
    handler: SupportHandler


class AdminSupportSummary(ResponseModel):
    # Open chats with a person to answer (not the AI assistant).
    open: int
    # Of those, nobody has picked up yet.
    unassigned: int
    # Chats assigned to this admin with customer messages they haven't read.
    mine_unread: int
