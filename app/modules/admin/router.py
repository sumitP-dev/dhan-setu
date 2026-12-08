"""Admin views of users, cards, payments and bill payments. Admin portal tokens only."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status

from app.common.enums import (
    BillCategory,
    BillPaymentStatus,
    CardNetwork,
    CardStatus,
    CardType,
    KycStatus,
    PaymentMethod,
    PaymentStatus,
    UserStatus,
)
from app.common.schemas import error_responses
from app.modules.admin.dependencies import AdminConsoleServiceDep
from app.modules.admin.schemas import (
    AdminBillPaymentDetail,
    AdminBillPaymentItem,
    AdminCardItem,
    AdminPaymentDetail,
    AdminPaymentItem,
    AdminUserDetail,
    AdminUserItem,
    Page,
)
from app.modules.admin_auth.dependencies import CurrentAdmin
from app.modules.bbps.dependencies import BbpsServiceDep

router = APIRouter(
    prefix="/admin",
    tags=["admin: users, cards and payments"],
    responses=error_responses(
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
    ),
)

SearchQuery = Annotated[
    str | None,
    Query(
        alias="q",
        min_length=2,
        max_length=100,
        description="Name, email or phone (cards: also the last 4 digits).",
    ),
]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=100_000)]


@router.get("/users")
async def list_users(
    admin: CurrentAdmin,
    service: AdminConsoleServiceDep,
    q: SearchQuery = None,
    kyc_status: KycStatus | None = None,
    account_status: Annotated[UserStatus | None, Query(alias="status")] = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[AdminUserItem]:
    """Everyone who signed up, newest first. Searches are recorded."""
    return await service.users(
        admin, query=q, kyc_status=kyc_status, status=account_status, limit=limit, offset=offset
    )


@router.get("/users/{user_id}", responses=error_responses(status.HTTP_404_NOT_FOUND))
async def get_user(
    user_id: uuid.UUID, admin: CurrentAdmin, service: AdminConsoleServiceDep
) -> AdminUserDetail:
    """One user: profile, KYC summary and all cards (removed ones too). Recorded."""
    return await service.user(admin, user_id)


@router.get("/cards")
async def list_cards(  # noqa: PLR0913  (query parameters)
    *,
    admin: CurrentAdmin,
    service: AdminConsoleServiceDep,
    q: SearchQuery = None,
    card_status: Annotated[CardStatus | None, Query(alias="status")] = None,
    network: CardNetwork | None = None,
    card_type: CardType | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[AdminCardItem]:
    """All saved cards, newest first, with their owners. Searches are recorded."""
    return await service.cards(
        admin,
        query=q,
        status=card_status,
        network=network,
        card_type=card_type,
        limit=limit,
        offset=offset,
    )


@router.get("/payments")
async def list_payments(  # noqa: PLR0913  (query parameters)
    *,
    admin: CurrentAdmin,
    service: AdminConsoleServiceDep,
    q: Annotated[
        str | None,
        Query(
            alias="q",
            min_length=2,
            max_length=100,
            description="Owner's name, email or phone, a payer's whole UPI ID, or a payment, "
            "order or gateway payment id.",
        ),
    ] = None,
    user_id: Annotated[uuid.UUID | None, Query(description="One user's payments.")] = None,
    payment_status: Annotated[PaymentStatus | None, Query(alias="status")] = None,
    method: PaymentMethod | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[AdminPaymentItem]:
    """All payments, newest first, including ones never taken to checkout ("created").
    Searches are recorded."""
    return await service.payments(
        admin,
        query=q,
        user_id=user_id,
        status=payment_status,
        method=method,
        limit=limit,
        offset=offset,
    )


@router.get("/payments/{payment_id}", responses=error_responses(status.HTTP_404_NOT_FOUND))
async def get_payment(
    payment_id: uuid.UUID, admin: CurrentAdmin, service: AdminConsoleServiceDep
) -> AdminPaymentDetail:
    """One payment with every status change. Recorded."""
    return await service.payment(admin, payment_id)


@router.get("/bill-payments")
async def list_bill_payments(  # noqa: PLR0913  (query parameters)
    *,
    admin: CurrentAdmin,
    service: AdminConsoleServiceDep,
    q: Annotated[
        str | None,
        Query(
            alias="q",
            min_length=2,
            max_length=100,
            description="Payer's name, email or phone, the biller's name, an account "
            "number, bill number or BBPS reference, or a bill payment or payment id.",
        ),
    ] = None,
    user_id: Annotated[uuid.UUID | None, Query(description="One user's bill payments.")] = None,
    bill_status: Annotated[BillPaymentStatus | None, Query(alias="status")] = None,
    category: BillCategory | None = None,
    needs_attention: Annotated[
        bool,
        Query(
            description="Only those waiting for the biller, or refused with the money not "
            "yet given back."
        ),
    ] = False,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[AdminBillPaymentItem]:
    """All bill payments, newest first, including ones never taken to checkout
    ("awaiting_payment"). Searches are recorded."""
    return await service.bill_payments(
        admin,
        query=q,
        user_id=user_id,
        status=bill_status,
        category=category,
        attention=needs_attention,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/bill-payments/{bill_payment_id}", responses=error_responses(status.HTTP_404_NOT_FOUND)
)
async def get_bill_payment(
    bill_payment_id: uuid.UUID, admin: CurrentAdmin, service: AdminConsoleServiceDep
) -> AdminBillPaymentDetail:
    """One bill payment, with the bill the biller sent and the user's payment. Recorded."""
    return await service.bill_payment(admin, bill_payment_id)


@router.post(
    "/bill-payments/{bill_payment_id}/recheck",
    responses=error_responses(status.HTTP_404_NOT_FOUND, status.HTTP_409_CONFLICT),
)
async def recheck_bill_payment(
    bill_payment_id: uuid.UUID,
    admin: CurrentAdmin,
    service: AdminConsoleServiceDep,
    bills: BbpsServiceDep,
) -> AdminBillPaymentDetail:
    """Check an unfinished bill payment now: its payment with the gateway, then the biller's
    answer (paying the biller if it was never reached). Never pays twice. 409
    bill_payment_settled if it's already final. Recorded."""
    return await service.recheck_bill_payment(admin, bill_payment_id, bills)
