"""Admin views of bill payments, and checking a stuck one again."""

import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.enums import RefundStatus
from app.modules.admin.models import AdminAuditLog
from app.modules.bbps.provider.fake import FakeBbpsProvider
from app.modules.payments.gateway.fake import FakePaymentGateway
from app.modules.payments.models import Payment
from tests.helpers import bearer, register_admin, register_kyc_verified
from tests.modules.bbps.test_bbps import (
    DTH,
    PAYER,
    fetched,
    get,
    pay_by_upi,
    started,
    verify,
)
from tests.modules.payments.test_payments import events

BILLS = "/api/v1/admin/bill-payments"
PAYMENTS = "/api/v1/admin/payments"
Headers = dict[str, str]


@pytest.fixture
def gateway(app: FastAPI) -> FakePaymentGateway:
    gateway: FakePaymentGateway = app.state.payment_gateway
    return gateway


@pytest.fixture
def provider(app: FastAPI) -> FakeBbpsProvider:
    provider: FakeBbpsProvider = app.state.bbps_provider
    return provider


@pytest.fixture
async def admin(client: AsyncClient, app: FastAPI) -> tuple[str, Headers]:
    body, headers = await register_admin(client, app)
    return body["user"]["id"], headers


@pytest.fixture
def admin_headers(admin: tuple[str, Headers]) -> Headers:
    return admin[1]


@pytest.fixture
async def asha(client: AsyncClient, app: FastAPI) -> dict[str, Any]:
    body = await register_kyc_verified(client, app)
    return {"id": body["user"]["id"], "auth": bearer(body["tokens"]["access_token"])}


async def admin_get(
    client: AsyncClient, url: str, headers: Headers, **params: Any
) -> dict[str, Any]:
    response = await client.get(url, headers=headers, params=params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def recheck(client: AsyncClient, headers: Headers, bill_payment_id: str) -> Any:
    return await client.post(f"{BILLS}/{bill_payment_id}/recheck", headers=headers)


def ids(page: dict[str, Any]) -> list[str]:
    return [item["id"] for item in page["items"]]


async def stuck_with_the_biller(
    client: AsyncClient,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
    account: str = "1234567890",
) -> dict[str, Any]:
    """Paid by UPI while the provider was down, and never opened again: processing."""
    bill = await fetched(client, asha["auth"], account)
    created = await started(client, asha["auth"], {"bill_id": bill["id"], "method": "upi"})
    provider.available = False
    result = gateway.complete_checkout(created["checkout"]["order_id"], upi_vpa=PAYER)
    paid = await verify(client, asha["auth"], created, result)
    assert paid["status"] == "processing"
    provider.available = True
    return paid


# ---- Access


async def test_needs_an_admin_portal_token(
    client: AsyncClient, app: FastAPI, asha: dict[str, Any]
) -> None:
    admin_body, _ = await register_admin(client, app)
    app_token = bearer(admin_body["tokens"]["access_token"])  # the admin's mobile-app token
    some_id = uuid.uuid4()
    for method, path in (
        ("GET", BILLS),
        ("GET", f"{BILLS}/{some_id}"),
        ("POST", f"{BILLS}/{some_id}/recheck"),
    ):
        assert (await client.request(method, path)).status_code == 401
        assert (await client.request(method, path, headers=app_token)).status_code == 401
        assert (await client.request(method, path, headers=asha["auth"])).status_code == 401


# ---- Lists


async def test_bill_payments_with_their_payment_and_owner(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
) -> None:
    paid = await pay_by_upi(client, asha["auth"], gateway)
    bill = await fetched(client, asha["auth"], "5555555555")
    never_paid = await started(client, asha["auth"], {"bill_id": bill["id"], "method": "upi"})

    page = await admin_get(client, BILLS, admin_headers)
    assert page["total"] == 2
    assert ids(page) == [never_paid["bill_payment"]["id"], paid["id"]]
    item = page["items"][1]
    assert item["status"] == "success"
    assert item["biller_id"] == "TESTELEC00KA01"
    assert item["biller_name"] == "Karnataka Power (Test)"
    assert item["category"] == "electricity"
    assert item["params"] == {"account_id": "1234567890"}
    assert item["customer_name"] == "Test Customer"
    assert item["amount_paise"] == paid["amount_paise"]
    assert item["bbps_txn_ref"] == paid["bbps_txn_ref"]
    assert item["needs_attention"] is False
    assert item["failure_code"] is None
    assert item["payment"]["id"] == paid["payment"]["id"]
    assert item["payment"]["status"] == "success"
    assert item["payment"]["method"] == "upi"
    assert item["payment"]["payer_vpa"] == PAYER
    assert item["payment"]["gateway_order_id"].startswith("order_")
    assert item["owner"]["id"] == asha["id"]
    # Started, never taken to checkout: admins still see it.
    assert page["items"][0]["status"] == "awaiting_payment"
    assert page["items"][0]["payment"]["status"] == "created"


async def test_filters(
    client: AsyncClient,
    app: FastAPI,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
) -> None:
    paid = await pay_by_upi(client, asha["auth"], gateway)
    refused = await pay_by_upi(client, asha["auth"], gateway, "1234562222")
    recharge = await started(
        client,
        asha["auth"],
        {
            "biller_id": DTH,
            "params": {"subscriber_id": "1234567890"},
            "amount_paise": 30_000,
            "method": "upi",
        },
    )
    other = await register_kyc_verified(
        client, app, email="ravi@example.com", phone="9123456780", full_name="Ravi Kumar"
    )
    ravis = await pay_by_upi(client, bearer(other["tokens"]["access_token"]), gateway)

    async def find(**params: Any) -> list[str]:
        return ids(await admin_get(client, BILLS, admin_headers, **params))

    assert await find(status="failed") == [refused["id"]]
    assert await find(status="success") == [ravis["id"], paid["id"]]
    assert await find(category="dth") == [recharge["bill_payment"]["id"]]
    assert await find(user_id=other["user"]["id"]) == [ravis["id"]]
    # Refunded in full: nothing to look at.
    assert await find(needs_attention="true") == []
    page = await admin_get(client, BILLS, admin_headers, limit=1, offset=1)
    assert page["total"] == 4
    assert len(page["items"]) == 1


async def test_search(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
) -> None:
    first = await pay_by_upi(client, asha["auth"], gateway, "1234567890")
    second = await pay_by_upi(client, asha["auth"], gateway, "9876543210")

    async def find(q: str) -> list[str]:
        return ids(await admin_get(client, BILLS, admin_headers, q=q))

    assert await find("1234567890") == [first["id"]]  # an account number
    assert await find("123456789") == []  # only the whole number
    assert await find(first["bill_number"]) == [first["id"]]
    assert await find(first["bbps_txn_ref"]) == [first["id"]]
    assert await find(first["bbps_txn_ref"].lower()) == [first["id"]]
    assert await find(first["id"]) == [first["id"]]
    assert await find(first["payment"]["id"]) == [first["id"]]
    assert await find("karnataka") == [second["id"], first["id"]]
    assert await find("asha") == [second["id"], first["id"]]  # the payer
    assert await find("nobody") == []


async def test_searches_and_views_are_recorded(
    client: AsyncClient,
    admin: tuple[str, Headers],
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    db_session: AsyncSession,
) -> None:
    admin_id, admin_headers = admin
    paid = await pay_by_upi(client, asha["auth"], gateway)
    await admin_get(client, BILLS, admin_headers, q="1234567890")
    await admin_get(client, BILLS, admin_headers, status="success")  # not a search
    await admin_get(client, f"{BILLS}/{paid['id']}", admin_headers)

    logs = (await db_session.scalars(select(AdminAuditLog))).all()
    assert [
        (str(log.admin_id), log.action, str(log.target_user_id), log.detail) for log in logs
    ] == [
        (admin_id, "search_bill_payments", "None", "1234567890"),
        (admin_id, "view_bill_payment", asha["id"], paid["id"]),
    ]


@pytest.mark.parametrize(
    "query", ["status=nope", "category=nope", "q=a", "limit=101", "user_id=nope"]
)
async def test_bad_queries(client: AsyncClient, admin_headers: Headers, query: str) -> None:
    assert (await client.get(f"{BILLS}?{query}", headers=admin_headers)).status_code == 422


# ---- One bill payment


async def test_detail_with_the_fetched_bill(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
) -> None:
    paid = await pay_by_upi(client, asha["auth"], gateway)

    detail = await admin_get(client, f"{BILLS}/{paid['id']}", admin_headers)
    assert detail["status"] == "success"
    assert detail["sent_to_biller_at"] is not None
    assert detail["completed_at"] is not None
    assert detail["can_recheck"] is False
    bill = detail["fetched_bill"]
    assert bill["bill_number"] == paid["bill_number"]
    assert bill["amount_paise"] == paid["amount_paise"]
    assert bill["provider_reference"]
    assert bill["fetched_at"] <= detail["created_at"]

    # The payment links back to the bill it paid.
    payment = await admin_get(client, f"{PAYMENTS}/{paid['payment']['id']}", admin_headers)
    assert payment["bill_payment_id"] == paid["id"]
    listed = await admin_get(client, PAYMENTS, admin_headers)
    assert listed["items"][0]["bill_payment_id"] == paid["id"]


async def test_a_recharge_has_no_fetched_bill(
    client: AsyncClient, admin_headers: Headers, asha: dict[str, Any]
) -> None:
    created = await started(
        client,
        asha["auth"],
        {
            "biller_id": DTH,
            "params": {"subscriber_id": "1234567890"},
            "amount_paise": 30_000,
            "method": "upi",
        },
    )
    detail = await admin_get(client, f"{BILLS}/{created['bill_payment']['id']}", admin_headers)
    assert detail["fetched_bill"] is None
    assert detail["status"] == "awaiting_payment"
    assert detail["can_recheck"] is True


async def test_a_refused_bill_says_why(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
) -> None:
    refused = await pay_by_upi(client, asha["auth"], gateway, "1234562222")

    detail = await admin_get(client, f"{BILLS}/{refused['id']}", admin_headers)
    assert detail["failure_code"] == "biller_declined"
    assert detail["failure_message"].startswith("The biller didn't accept")
    assert detail["payment"]["status"] == "refunded"
    assert detail["payment"]["refund_status"] == "processed"
    assert detail["payment"]["gateway_refund_id"].startswith("rfnd_")
    assert detail["needs_attention"] is False
    assert detail["can_recheck"] is False


async def test_unknown_bill_payment(client: AsyncClient, admin_headers: Headers) -> None:
    response = await client.get(f"{BILLS}/{uuid.uuid4()}", headers=admin_headers)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "bill_payment_not_found"
    assert (await client.get(f"{BILLS}/nope", headers=admin_headers)).status_code == 422
    response = await recheck(client, admin_headers, str(uuid.uuid4()))
    assert response.status_code == 404


# ---- Checking again


async def test_check_a_bill_stuck_with_the_biller(
    client: AsyncClient,
    admin: tuple[str, Headers],
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
    db_session: AsyncSession,
) -> None:
    admin_id, admin_headers = admin
    paid = await stuck_with_the_biller(client, asha, gateway, provider)

    page = await admin_get(client, BILLS, admin_headers, needs_attention="true")
    assert ids(page) == [paid["id"]]
    assert page["items"][0]["needs_attention"] is True
    detail = await admin_get(client, f"{BILLS}/{paid['id']}", admin_headers)
    assert detail["can_recheck"] is True

    # Still down: nothing changes, and it can be tried again.
    provider.available = False
    response = await recheck(client, admin_headers, paid["id"])
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "processing"

    provider.available = True
    response = await recheck(client, admin_headers, paid["id"])
    assert response.status_code == 200, response.text
    done = response.json()
    assert done["status"] == "success"
    assert done["bbps_txn_ref"].startswith("TEST")
    assert done["needs_attention"] is False
    assert done["can_recheck"] is False
    assert len(provider.payments) == 1  # the biller was paid once
    assert (await get(client, asha["auth"], paid["id"]))["status"] == "success"

    # Final now.
    response = await recheck(client, admin_headers, paid["id"])
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "bill_payment_settled"

    logs = (
        await db_session.scalars(
            select(AdminAuditLog).where(AdminAuditLog.action == "recheck_bill_payment")
        )
    ).all()
    assert [(str(log.admin_id), str(log.target_user_id), log.detail) for log in logs] == [
        (admin_id, asha["id"], paid["id"])
    ] * 2  # the refused 409 changed nothing and isn't kept


async def test_check_a_bill_paid_in_checkout_but_never_confirmed(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
) -> None:
    """The user paid, then the app closed before it told us: admins can finish it."""
    bill = await fetched(client, asha["auth"])
    created = await started(client, asha["auth"], {"bill_id": bill["id"], "method": "upi"})
    gateway.complete_checkout(created["checkout"]["order_id"], upi_vpa=PAYER)

    response = await recheck(client, admin_headers, created["bill_payment"]["id"])
    assert response.status_code == 200, response.text
    done = response.json()
    assert done["status"] == "success"
    assert done["payment"]["status"] == "success"
    assert len(provider.payments) == 1


async def test_check_a_refused_bill_whose_refund_did_not_go_through(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
    db_session: AsyncSession,
) -> None:
    paid = await stuck_with_the_biller(client, asha, gateway, provider, "1234562222")
    # The biller refuses, but the gateway is down when the money should go back.
    gateway.unavailable = True
    response = await recheck(client, admin_headers, paid["id"])
    assert response.status_code == 200, response.text
    refused = response.json()
    assert refused["status"] == "failed"
    assert refused["failure_code"] == "biller_declined"
    assert refused["payment"]["status"] == "success"
    assert refused["payment"]["refund_status"] == "pending"
    assert refused["needs_attention"] is True
    assert refused["can_recheck"] is True

    # Still down: a 503, and nothing changes.
    response = await recheck(client, admin_headers, paid["id"])
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "payment_gateway_unavailable"

    gateway.unavailable = False
    response = await recheck(client, admin_headers, paid["id"])
    assert response.status_code == 200, response.text
    done = response.json()
    assert done["payment"]["status"] == "refunded"
    assert done["payment"]["refund_status"] == "processed"
    assert done["needs_attention"] is False
    assert done["can_recheck"] is False
    assert len(gateway.refunds) == 1
    assert (await events(db_session, paid["payment"]["id"]))[-1] == (
        "success",
        "refunded",
        "biller_declined",
    )


async def test_a_refund_made_by_a_call_that_timed_out_is_not_made_again(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
    db_session: AsyncSession,
) -> None:
    paid = await stuck_with_the_biller(client, asha, gateway, provider, "1234562222")
    gateway.unavailable = True
    await recheck(client, admin_headers, paid["id"])  # refund left pending
    gateway.unavailable = False
    # Meanwhile the refund did happen at the gateway (e.g. from its dashboard).
    detail = await admin_get(client, f"{BILLS}/{paid['id']}", admin_headers)
    order_payment = gateway.payments[detail["payment"]["gateway_payment_id"]]
    await gateway.refund_payment(order_payment.id, order_payment.amount_paise, receipt="dash")

    response = await recheck(client, admin_headers, paid["id"])
    assert response.status_code == 200, response.text
    assert response.json()["payment"]["status"] == "refunded"
    assert len(gateway.refunds) == 1  # not refunded twice


async def test_a_bill_whose_payment_failed_can_still_be_checked(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
) -> None:
    """A failed payment can still succeed late (a retry in checkout on the same order)."""
    bill = await fetched(client, asha["auth"])
    created = await started(client, asha["auth"], {"bill_id": bill["id"], "method": "upi"})
    from app.modules.payments.gateway.base import GatewayPaymentStatus  # noqa: PLC0415

    order_id = created["checkout"]["order_id"]
    failed = await verify(
        client,
        asha["auth"],
        created,
        gateway.complete_checkout(order_id, upi_vpa=PAYER, status=GatewayPaymentStatus.FAILED),
    )
    assert failed["failure_code"] == "payment_failed"
    detail = await admin_get(client, f"{BILLS}/{failed['id']}", admin_headers)
    assert detail["can_recheck"] is True
    assert detail["needs_attention"] is False


async def test_a_refund_whose_webhook_was_missed(
    client: AsyncClient,
    admin_headers: Headers,
    asha: dict[str, Any],
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
    db_session: AsyncSession,
) -> None:
    """The gateway took the refund ("requested") and finished it, but we never heard."""
    paid = await stuck_with_the_biller(client, asha, gateway, provider, "1234562222")
    gateway.unavailable = True
    await recheck(client, admin_headers, paid["id"])  # refund left pending
    gateway.unavailable = False
    detail = await admin_get(client, f"{BILLS}/{paid['id']}", admin_headers)
    order_payment = gateway.payments[detail["payment"]["gateway_payment_id"]]
    refund = await gateway.refund_payment(
        order_payment.id, order_payment.amount_paise, receipt="late"
    )
    payment = await db_session.get(Payment, uuid.UUID(paid["payment"]["id"]))
    assert payment is not None
    payment.refund_status = RefundStatus.REQUESTED
    payment.gateway_refund_id = refund.id
    await db_session.commit()

    response = await recheck(client, admin_headers, paid["id"])
    assert response.status_code == 200, response.text
    assert response.json()["payment"]["status"] == "refunded"
    assert response.json()["payment"]["refund_status"] == "processed"
    assert len(gateway.refunds) == 1
