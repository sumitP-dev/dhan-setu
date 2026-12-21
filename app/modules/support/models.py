import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.common.enums import SupportCategory, SupportHandler, SupportSender, SupportTicketStatus
from app.core.database import Base, TimestampMixin, UTCDateTime, UUIDPrimaryKeyMixin, str_enum


class SupportTicket(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One support chat with a customer. The AI assistant or a person handles it."""

    __tablename__ = "support_tickets"
    __table_args__ = (
        Index("ix_support_tickets_user_last_message", "user_id", "last_message_at"),
        Index("ix_support_tickets_status_last_message", "status", "last_message_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    subject: Mapped[str] = mapped_column(String(120))
    category: Mapped[SupportCategory] = mapped_column(str_enum(SupportCategory, length=24))
    status: Mapped[SupportTicketStatus] = mapped_column(
        str_enum(SupportTicketStatus, length=24),
        default=SupportTicketStatus.OPEN,
        server_default="open",
    )
    handler: Mapped[SupportHandler] = mapped_column(
        str_enum(SupportHandler, length=8),
        default=SupportHandler.HUMAN,
        server_default="human",
    )
    # Why the AI assistant handed the chat to a person, e.g. "customer_asked".
    handover_reason: Mapped[str | None] = mapped_column(String(64))
    # The assistant's note for the support team when it handed the chat over.
    handover_note: Mapped[str | None] = mapped_column(Text)
    assigned_admin_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    # The payment the chat is about (bill payments: the payment that paid the bill).
    payment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("payments.id", ondelete="RESTRICT"), index=True
    )
    # Messages are numbered 1, 2, 3... per chat, so clients can ask for "after N".
    message_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_message_at: Mapped[datetime] = mapped_column(UTCDateTime)
    # The last message number each side has seen, for unread counts.
    customer_read_seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    admin_read_seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # The AI assistant's Managed Agents session for this chat.
    ai_session_id: Mapped[str | None] = mapped_column(String(64))
    # The last message number the assistant has read or written.
    ai_seen_seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # A reply is being written; the background job finishes it after a restart.
    ai_turn_open: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # Replies the assistant has written in this chat.
    ai_turns: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    def __repr__(self) -> str:
        return f"SupportTicket(id={self.id!s}, status={self.status!s})"


class SupportMessage(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A message in a support chat. Never updated or deleted. Card numbers are masked
    before the text is stored."""

    __tablename__ = "support_messages"
    __table_args__ = (
        UniqueConstraint("ticket_id", "seq", name="uq_support_messages_ticket_seq"),
        UniqueConstraint(
            "ticket_id", "client_message_id", name="uq_support_messages_ticket_client_message_id"
        ),
        CheckConstraint("seq > 0", name="seq_positive"),
    )

    ticket_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("support_tickets.id", ondelete="RESTRICT")
    )
    seq: Mapped[int] = mapped_column(Integer)
    sender: Mapped[SupportSender] = mapped_column(str_enum(SupportSender, length=16))
    # The customer or the admin who wrote it; null for the AI assistant and system notes.
    sender_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    body: Mapped[str] = mapped_column(Text)
    # Set by the app, so a message sent twice (a retry) is stored once.
    client_message_id: Mapped[str | None] = mapped_column(String(64))

    def __repr__(self) -> str:
        return f"SupportMessage(ticket_id={self.ticket_id!s}, seq={self.seq})"
