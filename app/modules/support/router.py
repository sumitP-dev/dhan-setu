"""Support chats for customers. Open to every signed-in customer, KYC or not: people
often need help with KYC itself."""

import uuid
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Query, status

from app.common.enums import SupportHandler
from app.common.schemas import error_responses
from app.modules.auth.dependencies import CurrentUser
from app.modules.support.dependencies import SupportAssistantDep, SupportServiceDep
from app.modules.support.schemas import (
    SupportMessageCreate,
    SupportMessageList,
    SupportMessageRead,
    SupportReadUpTo,
    SupportSummary,
    SupportTicketCreate,
    SupportTicketCreated,
    SupportTicketPage,
    SupportTicketRead,
)

router = APIRouter(
    prefix="/support",
    tags=["support"],
    responses=error_responses(status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
)

AfterSeq = Annotated[int, Query(ge=0, description="Only messages after this number.")]
MessageLimit = Annotated[int, Query(ge=1, le=200)]
_TICKET_ERRORS = error_responses(status.HTTP_404_NOT_FOUND, status.HTTP_422_UNPROCESSABLE_CONTENT)


@router.post(
    "/tickets",
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(
        status.HTTP_404_NOT_FOUND,
        status.HTTP_409_CONFLICT,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        status.HTTP_429_TOO_MANY_REQUESTS,
    ),
)
async def create_ticket(
    user: CurrentUser,
    service: SupportServiceDep,
    assistant: SupportAssistantDep,
    background: BackgroundTasks,
    data: SupportTicketCreate,
) -> SupportTicketCreated:
    """Start a chat with its first message, optionally about one of your payments. When
    the AI assistant is on, it answers first; its reply shows up in the messages. Sending
    again with the same client_message_id (a retry) returns the chat it already made."""
    created, is_new = await service.create_ticket(user, data)
    if assistant is not None and is_new and created.ticket.handler is SupportHandler.AI:
        # Runs after the response, once the chat is saved.
        background.add_task(assistant.reply, created.ticket.id)
    return created


@router.get("/tickets", responses=error_responses(status.HTTP_422_UNPROCESSABLE_CONTENT))
async def list_tickets(
    user: CurrentUser,
    service: SupportServiceDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> SupportTicketPage:
    """Your chats, the most recently active first."""
    return await service.tickets(user, limit=limit, offset=offset)


@router.get("/summary")
async def summary(user: CurrentUser, service: SupportServiceDep) -> SupportSummary:
    """How many chats have replies you haven't seen (for a badge)."""
    return await service.summary(user)


@router.get("/tickets/{ticket_id}", responses=_TICKET_ERRORS)
async def get_ticket(
    ticket_id: uuid.UUID, user: CurrentUser, service: SupportServiceDep
) -> SupportTicketRead:
    return await service.ticket(user, ticket_id)


@router.get("/tickets/{ticket_id}/messages", responses=_TICKET_ERRORS)
async def list_messages(
    ticket_id: uuid.UUID,
    user: CurrentUser,
    service: SupportServiceDep,
    after_seq: AfterSeq = 0,
    limit: MessageLimit = 100,
) -> SupportMessageList:
    """Messages in order. Poll with after_seq set to the last number you have."""
    return await service.messages(user, ticket_id, after_seq=after_seq, limit=limit)


@router.post(
    "/tickets/{ticket_id}/messages",
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(
        status.HTTP_404_NOT_FOUND,
        status.HTTP_409_CONFLICT,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        status.HTTP_429_TOO_MANY_REQUESTS,
    ),
)
async def send_message(
    ticket_id: uuid.UUID,
    user: CurrentUser,
    service: SupportServiceDep,
    assistant: SupportAssistantDep,
    background: BackgroundTasks,
    data: SupportMessageCreate,
) -> SupportMessageRead:
    """Write in a chat. Writing in a resolved chat opens it again."""
    message, assistant_answers = await service.send(user, ticket_id, data)
    if assistant is not None and assistant_answers:
        background.add_task(assistant.reply, ticket_id)
    return message


@router.post("/tickets/{ticket_id}/handover", responses=_TICKET_ERRORS)
async def ask_for_person(
    ticket_id: uuid.UUID, user: CurrentUser, service: SupportServiceDep
) -> SupportTicketRead:
    """Talk to a person instead of the AI assistant."""
    return await service.ask_for_person(user, ticket_id)


@router.post(
    "/tickets/{ticket_id}/read", status_code=status.HTTP_204_NO_CONTENT, responses=_TICKET_ERRORS
)
async def mark_read(
    ticket_id: uuid.UUID, user: CurrentUser, service: SupportServiceDep, data: SupportReadUpTo
) -> None:
    """You've seen messages up to this number."""
    await service.mark_read(user, ticket_id, data.seq)


@router.post("/tickets/{ticket_id}/resolve", responses=_TICKET_ERRORS)
async def resolve(
    ticket_id: uuid.UUID, user: CurrentUser, service: SupportServiceDep
) -> SupportTicketRead:
    """Close the chat. Writing in it again opens it."""
    return await service.resolve(user, ticket_id)
