import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status

from app.common.idempotency import IdempotencyKey
from app.common.schemas import error_responses
from app.modules.beneficiaries.dependencies import TransferServiceDep
from app.modules.beneficiaries.schemas import (
    TransferCreate,
    TransferCreated,
    TransferList,
    TransferRead,
)
from app.modules.beneficiaries.transfers import (
    TRANSFER_FAILURE_MESSAGES,
    NewTransfer,
    TransferResult,
)
from app.modules.kyc.dependencies import VerifiedUser
from app.modules.payments.dependencies import PaymentGatewayDep
from app.modules.payments.router import payment_read
from app.modules.payments.schemas import CheckoutOptions, PaymentVerify

router = APIRouter(
    prefix="/transfers",
    tags=["transfers"],
    responses=error_responses(status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
)

_UPSTREAM_ERRORS = (status.HTTP_502_BAD_GATEWAY, status.HTTP_503_SERVICE_UNAVAILABLE)


def _transfer_read(result: TransferResult) -> TransferRead:
    transfer = result.transfer
    code = transfer.failure_code
    return TransferRead(
        id=transfer.id,
        status=transfer.status,
        beneficiary_id=transfer.beneficiary_id,
        beneficiary_name=transfer.beneficiary_name,
        bank_name=transfer.bank_name,
        ifsc=transfer.ifsc,
        account_last4=transfer.account_last4,
        amount_paise=transfer.amount_paise,
        note=transfer.note,
        utr=transfer.utr,
        failure_code=code,
        failure_message=TRANSFER_FAILURE_MESSAGES.get(code) if code else None,
        created_at=transfer.created_at,
        completed_at=transfer.completed_at,
        payment=payment_read(result.payment),
    )


@router.get("", responses=error_responses(status.HTTP_422_UNPROCESSABLE_CONTENT))
async def list_transfers(
    user: VerifiedUser,
    service: TransferServiceDep,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
) -> TransferList:
    """Your transfers to beneficiaries, newest first. Ones whose checkout was never
    completed aren't listed."""
    page = await service.list_transfers(user, limit=limit, cursor=cursor)
    return TransferList(
        items=[_transfer_read(item) for item in page.items], next_cursor=page.next_cursor
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(
        status.HTTP_404_NOT_FOUND,
        status.HTTP_409_CONFLICT,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        status.HTTP_429_TOO_MANY_REQUESTS,
        *_UPSTREAM_ERRORS,
    ),
)
async def create_transfer(
    body: TransferCreate,
    user: VerifiedUser,
    service: TransferServiceDep,
    gateway: PaymentGatewayDep,
    idempotency_key: IdempotencyKey,
) -> TransferCreated:
    """Start paying a beneficiary by card or UPI. Open checkout with `checkout`, then send
    its result to POST /transfers/{id}/verify. Limits: transfer_daily_limit and, for a
    beneficiary added recently, new_beneficiary_limit (422). Retrying with the same
    Idempotency-Key and body returns the same transfer; a different body is refused (409)."""
    result = await service.create_transfer(
        user,
        idempotency_key,
        NewTransfer(
            beneficiary_id=body.beneficiary_id,
            amount_paise=body.amount_paise,
            method=body.method,
            card_id=body.card_id,
            note=body.note,
        ),
    )
    payment = result.payment
    return TransferCreated(
        transfer=_transfer_read(result),
        checkout=CheckoutOptions(
            key_id=gateway.key_id,
            order_id=payment.payment.gateway_order_id,
            customer_id=payment.card.gateway_customer_id if payment.card else "",
            method=body.method,
        ),
    )


@router.post(
    "/{transfer_id}/verify",
    responses=error_responses(
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_404_NOT_FOUND,
        status.HTTP_409_CONFLICT,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        *_UPSTREAM_ERRORS,
    ),
)
async def verify_transfer(
    transfer_id: uuid.UUID, body: PaymentVerify, user: VerifiedUser, service: TransferServiceDep
) -> TransferRead:
    """Send checkout's razorpay_payment_id and razorpay_signature. Once the payment has
    gone through, the bank account is paid. Safe to repeat."""
    result = await service.verify_transfer(
        user, transfer_id, gateway_payment_id=body.payment_id, signature=body.signature
    )
    return _transfer_read(result)


@router.get(
    "/{transfer_id}",
    responses=error_responses(status.HTTP_404_NOT_FOUND, status.HTTP_422_UNPROCESSABLE_CONTENT),
)
async def get_transfer(
    transfer_id: uuid.UUID, user: VerifiedUser, service: TransferServiceDep
) -> TransferRead:
    """Poll this while the status is processing (or the payment is pending)."""
    return _transfer_read(await service.get_transfer(user, transfer_id))
