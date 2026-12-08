import uuid
from typing import Annotated

from fastapi import APIRouter, Path, Query, status

from app.common.enums import BillCategory
from app.common.idempotency import IdempotencyKey
from app.common.schemas import error_responses
from app.modules.bbps.dependencies import BbpsServiceDep
from app.modules.bbps.provider.base import BILLER_ID_PATTERN, Biller
from app.modules.bbps.schemas import (
    BillerList,
    BillerParamRead,
    BillerRead,
    BillFetchRequest,
    BillPaymentCreate,
    BillPaymentCreated,
    BillPaymentList,
    BillPaymentRead,
    BillRead,
    CategoryRead,
)
from app.modules.bbps.service import (
    BILL_FAILURE_MESSAGES,
    CATEGORY_NAMES,
    BillPaymentResult,
    NewBillPayment,
)
from app.modules.kyc.dependencies import VerifiedUser
from app.modules.payments.dependencies import PaymentGatewayDep
from app.modules.payments.router import payment_read
from app.modules.payments.schemas import CheckoutOptions, PaymentVerify

router = APIRouter(
    prefix="/bbps",
    tags=["bill payments"],
    responses=error_responses(
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
        status.HTTP_503_SERVICE_UNAVAILABLE,
    ),
)

_PROVIDER_ERRORS = (status.HTTP_502_BAD_GATEWAY, status.HTTP_503_SERVICE_UNAVAILABLE)
BillerId = Annotated[str, Path(pattern=BILLER_ID_PATTERN)]


def _biller_read(biller: Biller) -> BillerRead:
    return BillerRead(
        id=biller.id,
        name=biller.name,
        category=biller.category,
        region=biller.region,
        params=[
            BillerParamRead(key=p.key, label=p.label, pattern=p.pattern, hint=p.hint)
            for p in biller.params
        ],
        fetch_supported=biller.fetch_supported,
        min_amount_paise=biller.min_amount_paise,
        max_amount_paise=biller.max_amount_paise,
    )


def _bill_payment_read(result: BillPaymentResult) -> BillPaymentRead:
    bill = result.bill_payment
    code = bill.failure_code
    return BillPaymentRead(
        id=bill.id,
        status=bill.status,
        biller_id=bill.biller_id,
        biller_name=bill.biller_name,
        category=bill.category,
        params=dict(bill.params),
        customer_name=bill.customer_name,
        bill_number=bill.bill_number,
        due_date=bill.due_date,
        amount_paise=bill.amount_paise,
        bbps_txn_ref=bill.bbps_txn_ref,
        failure_code=code,
        failure_message=BILL_FAILURE_MESSAGES.get(code) if code else None,
        created_at=bill.created_at,
        completed_at=bill.completed_at,
        payment=payment_read(result.payment),
    )


@router.get("/categories")
async def list_categories(user: VerifiedUser, service: BbpsServiceDep) -> list[CategoryRead]:
    """Kinds of bills that can be paid, with how many billers each has."""
    return [
        CategoryRead(id=category, name=CATEGORY_NAMES[category], biller_count=count)
        for category, count in await service.categories()
    ]


@router.get("/billers", responses=error_responses(status.HTTP_422_UNPROCESSABLE_CONTENT))
async def list_billers(
    user: VerifiedUser,
    service: BbpsServiceDep,
    category: BillCategory | None = None,
    q: Annotated[str | None, Query(min_length=1, max_length=50)] = None,
) -> BillerList:
    """Billers by name, optionally of one category or matching `q`."""
    billers = await service.billers(category=category, query=q)
    return BillerList(items=[_biller_read(biller) for biller in billers])


@router.get(
    "/billers/{biller_id}",
    responses=error_responses(status.HTTP_404_NOT_FOUND, status.HTTP_422_UNPROCESSABLE_CONTENT),
)
async def get_biller(
    biller_id: BillerId, user: VerifiedUser, service: BbpsServiceDep
) -> BillerRead:
    return _biller_read(await service.biller(biller_id))


@router.post(
    "/bills/fetch",
    responses=error_responses(
        status.HTTP_404_NOT_FOUND,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        status.HTTP_429_TOO_MANY_REQUESTS,
        *_PROVIDER_ERRORS,
    ),
)
async def fetch_bill(
    body: BillFetchRequest, user: VerifiedUser, service: BbpsServiceDep
) -> BillRead:
    """Ask the biller for the account's bill. 404 bill_account_not_found if the biller
    has no such account; 422 no_bill_due if nothing is due."""
    fetch = await service.fetch_bill(user, body.biller_id, body.params)
    return BillRead.model_validate(fetch, from_attributes=True)


@router.get("/payments", responses=error_responses(status.HTTP_422_UNPROCESSABLE_CONTENT))
async def list_bill_payments(
    user: VerifiedUser,
    service: BbpsServiceDep,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
) -> BillPaymentList:
    """Your bill payments, newest first. Ones whose checkout was never completed aren't
    listed."""
    page = await service.list_bill_payments(user, limit=limit, cursor=cursor)
    return BillPaymentList(
        items=[_bill_payment_read(item) for item in page.items], next_cursor=page.next_cursor
    )


@router.post(
    "/payments",
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(
        status.HTTP_404_NOT_FOUND,
        status.HTTP_409_CONFLICT,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        status.HTTP_429_TOO_MANY_REQUESTS,
        *_PROVIDER_ERRORS,
    ),
)
async def create_bill_payment(
    body: BillPaymentCreate,
    user: VerifiedUser,
    service: BbpsServiceDep,
    gateway: PaymentGatewayDep,
    idempotency_key: IdempotencyKey,
) -> BillPaymentCreated:
    """Start paying a bill by card or UPI. Open checkout with `checkout`, then send its
    result to POST /bbps/payments/{id}/verify. Retrying with the same Idempotency-Key and
    body returns the same bill payment; a different body with that key is refused (409)."""
    result = await service.create_bill_payment(
        user,
        idempotency_key,
        NewBillPayment(
            method=body.method,
            card_id=body.card_id,
            bill_id=body.bill_id,
            biller_id=body.biller_id,
            params=body.params,
            amount_paise=body.amount_paise,
        ),
    )
    payment = result.payment
    return BillPaymentCreated(
        bill_payment=_bill_payment_read(result),
        checkout=CheckoutOptions(
            key_id=gateway.key_id,
            order_id=payment.payment.gateway_order_id,
            customer_id=payment.card.gateway_customer_id if payment.card else "",
            method=body.method,
        ),
    )


@router.post(
    "/payments/{bill_payment_id}/verify",
    responses=error_responses(
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_404_NOT_FOUND,
        status.HTTP_409_CONFLICT,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        *_PROVIDER_ERRORS,
    ),
)
async def verify_bill_payment(
    bill_payment_id: uuid.UUID, body: PaymentVerify, user: VerifiedUser, service: BbpsServiceDep
) -> BillPaymentRead:
    """Send checkout's razorpay_payment_id and razorpay_signature. Once the payment has
    gone through, the biller is paid. Safe to repeat."""
    result = await service.verify_bill_payment(
        user, bill_payment_id, gateway_payment_id=body.payment_id, signature=body.signature
    )
    return _bill_payment_read(result)


@router.get(
    "/payments/{bill_payment_id}",
    responses=error_responses(status.HTTP_404_NOT_FOUND, status.HTTP_422_UNPROCESSABLE_CONTENT),
)
async def get_bill_payment(
    bill_payment_id: uuid.UUID, user: VerifiedUser, service: BbpsServiceDep
) -> BillPaymentRead:
    """Poll this while the status is processing (or the payment is pending)."""
    return _bill_payment_read(await service.get_bill_payment(user, bill_payment_id))
