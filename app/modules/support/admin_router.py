"""Support inbox for the admin portal. Admin portal tokens only."""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Query, status

from app.common.enums import SupportHandler, SupportTicketStatus
from app.common.schemas import error_responses
from app.modules.admin_auth.dependencies import CurrentAdmin
from app.modules.support.dependencies import SupportServiceDep
from app.modules.support.schemas import (
    AdminSupportAssign,
    AdminSupportMessageList,
    AdminSupportMessageRead,
    AdminSupportPerson,
    AdminSupportStatusUpdate,
    AdminSupportSummary,
    AdminSupportTicketDetail,
    AdminSupportTicketPage,
    SupportMessageCreate,
    SupportReadUpTo,
)

router = APIRouter(
    prefix="/admin/support",
    tags=["admin: support"],
    responses=error_responses(
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
    ),
)

_NOT_FOUND = error_responses(status.HTTP_404_NOT_FOUND)


@router.get("/tickets")
async def list_tickets(  # noqa: PLR0913  (query parameters)
    *,
    admin: CurrentAdmin,
    service: SupportServiceDep,
    ticket_status: Annotated[SupportTicketStatus | None, Query(alias="status")] = None,
    handler: SupportHandler | None = None,
    assigned: Literal["any", "me", "unassigned"] = "any",
    q: Annotated[
        str | None,
        Query(
            min_length=2, max_length=100, description="Subject, or customer name, email or phone."
        ),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> AdminSupportTicketPage:
    """Support chats, the most recently active first."""
    return await service.admin_tickets(
        admin,
        status=ticket_status,
        handler=handler,
        assigned=assigned,
        search=q,
        limit=limit,
        offset=offset,
    )


@router.get("/summary")
async def summary(admin: CurrentAdmin, service: SupportServiceDep) -> AdminSupportSummary:
    """Counts for the sidebar."""
    return await service.admin_summary(admin)


@router.get("/admins")
async def admins(_admin: CurrentAdmin, service: SupportServiceDep) -> list[AdminSupportPerson]:
    """Active admins, by name, to assign chats to."""
    return await service.admin_people()


@router.get("/tickets/{ticket_id}", responses=_NOT_FOUND)
async def get_ticket(
    ticket_id: uuid.UUID, admin: CurrentAdmin, service: SupportServiceDep
) -> AdminSupportTicketDetail:
    """One chat with its customer and linked payment. Recorded in the audit log."""
    return await service.admin_ticket(admin, ticket_id)


@router.get("/tickets/{ticket_id}/messages", responses=_NOT_FOUND)
async def list_messages(
    ticket_id: uuid.UUID,
    _admin: CurrentAdmin,
    service: SupportServiceDep,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> AdminSupportMessageList:
    """Messages in order. Poll with after_seq set to the last number you have."""
    return await service.admin_messages(ticket_id, after_seq=after_seq, limit=limit)


@router.post(
    "/tickets/{ticket_id}/messages",
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(status.HTTP_404_NOT_FOUND, status.HTTP_409_CONFLICT),
)
async def reply(
    ticket_id: uuid.UUID,
    admin: CurrentAdmin,
    service: SupportServiceDep,
    data: SupportMessageCreate,
) -> AdminSupportMessageRead:
    """Answer the customer. Assigns the chat to you if nobody has it, and takes it over
    from the AI assistant."""
    return await service.admin_reply(admin, ticket_id, data)


@router.post("/tickets/{ticket_id}/assign", responses=_NOT_FOUND)
async def assign(
    ticket_id: uuid.UUID, admin: CurrentAdmin, service: SupportServiceDep, data: AdminSupportAssign
) -> AdminSupportTicketDetail:
    """Give the chat to an admin (or nobody)."""
    return await service.assign(admin, ticket_id, data.admin_id)


@router.post("/tickets/{ticket_id}/status", responses=_NOT_FOUND)
async def set_status(
    ticket_id: uuid.UUID,
    admin: CurrentAdmin,
    service: SupportServiceDep,
    data: AdminSupportStatusUpdate,
) -> AdminSupportTicketDetail:
    """Resolving tells the customer in the chat."""
    return await service.set_status(admin, ticket_id, data.status)


@router.post(
    "/tickets/{ticket_id}/read", status_code=status.HTTP_204_NO_CONTENT, responses=_NOT_FOUND
)
async def mark_read(
    ticket_id: uuid.UUID, _admin: CurrentAdmin, service: SupportServiceDep, data: SupportReadUpTo
) -> None:
    await service.admin_mark_read(ticket_id, data.seq)
