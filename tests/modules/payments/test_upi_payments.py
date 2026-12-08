"""UPI as a way to pay: a UPI order only accepts money paid by UPI."""

from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.payments.gateway.base import GatewayPaymentStatus
from app.modules.payments.gateway.fake import CheckoutResult, FakePaymentGateway
from tests.helpers import (
    add_saved_card,
    bearer,
    new_idempotency_key,
    register,
    register_admin,
    register_kyc_verified,
)
from tests.modules.payments.test_payments import events, pay_with_card

PAYMENTS = "/api/v1/payments"
PAYER = "asha.verma@okhdfcbank"


@pytest.fixture
def gateway(app: FastAPI) -> FakePaymentGateway:
    gateway: FakePaymentGateway = app.state.payment_gateway
    return gateway


@pytest.fixture
async def auth(client: AsyncClient, app: FastAPI) -> dict[str, str]:
    body = await register_kyc_verified(client, app)
    return bearer(body["tokens"]["access_token"])


async def create(
    client: AsyncClient, auth: dict[str, str], body: dict[str, Any], key: str | None = None
) -> Response:
    return await client.post(
        f"{PAYMENTS}/orders",
        headers=auth | {"Idempotency-Key": key or new_idempotency_key()},
        json=body,
    )


async def upi_order(
    client: AsyncClient, auth: dict[str, str], amount: int = 25_000, **extra: Any
) -> dict[str, Any]:
    response = await create(client, auth, {"amount_paise": amount, "method": "upi", **extra})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def verify(
    client: AsyncClient, auth: dict[str, str], payment_id: str, result: CheckoutResult
) -> dict[str, Any]:
    response = await client.post(
        f"{PAYMENTS}/{payment_id}/verify",
        headers=auth,
        json={"payment_id": result.payment_id, "signature": result.signature},
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_pay_by_upi(
    client: AsyncClient,
    auth: dict[str, str],
    gateway: FakePaymentGateway,
    db_session: AsyncSession,
) -> None:
    order = await upi_order(client, auth, description="Rent share")
    payment = order["payment"]

    assert payment["method"] == "upi"
    assert payment["status"] == "created"
    assert payment["card"] is None
    assert payment["payer_vpa"] is None
    # Checkout opens for UPI only, with no saved cards to list.
    assert order["checkout"]["method"] == "upi"
    assert order["checkout"]["customer_id"] == ""

    result = gateway.complete_checkout(order["checkout"]["order_id"], upi_vpa=PAYER)
    body = await verify(client, auth, payment["id"], result)

    assert body["status"] == "success"
    assert body["payer_vpa"] == PAYER
    assert body["description"] == "Rent share"
    assert body["paid_at"] is not None
    assert await events(db_session, payment["id"]) == [
        (None, "created", "order_created"),
        ("created", "pending", "checkout_verified"),
        ("pending", "success", "checkout_verified"),
    ]


async def test_authorized_upi_payment_is_captured(
    client: AsyncClient, auth: dict[str, str], gateway: FakePaymentGateway
) -> None:
    order = await upi_order(client, auth)
    result = gateway.complete_checkout(
        order["checkout"]["order_id"], upi_vpa=PAYER, status=GatewayPaymentStatus.AUTHORIZED
    )

    body = await verify(client, auth, order["payment"]["id"], result)

    assert body["status"] == "success"
    assert gateway.payments[result.payment_id].status == GatewayPaymentStatus.CAPTURED


async def test_declined_upi_payment_fails_without_taking_money(
    client: AsyncClient, auth: dict[str, str], gateway: FakePaymentGateway
) -> None:
    order = await upi_order(client, auth)
    result = gateway.complete_checkout(
        order["checkout"]["order_id"], upi_vpa=PAYER, status=GatewayPaymentStatus.FAILED
    )

    body = await verify(client, auth, order["payment"]["id"], result)

    assert body["status"] == "failed"
    assert body["failure_code"] == "payment_failed"
    assert body["refund_status"] is None
    assert body["payer_vpa"] is None  # only recorded for money that was taken


async def test_upi_order_paid_by_card_is_refused_and_refunded(
    client: AsyncClient, auth: dict[str, str], gateway: FakePaymentGateway
) -> None:
    order = await upi_order(client, auth)
    # The user switched to a card inside checkout.
    result = gateway.complete_checkout(order["checkout"]["order_id"])

    body = await verify(client, auth, order["payment"]["id"], result)

    assert body["status"] == "failed"
    assert body["failure_code"] == "method_not_allowed"
    assert body["failure_message"] == (
        "Pay with UPI, as you chose. Any amount taken has been refunded."
    )
    assert body["refund_status"] == "processed"
    assert gateway.payments[result.payment_id].status == GatewayPaymentStatus.REFUNDED


async def test_authorized_card_payment_on_upi_order_is_never_captured(
    client: AsyncClient, auth: dict[str, str], gateway: FakePaymentGateway
) -> None:
    order = await upi_order(client, auth)
    result = gateway.complete_checkout(
        order["checkout"]["order_id"], status=GatewayPaymentStatus.AUTHORIZED
    )

    body = await verify(client, auth, order["payment"]["id"], result)

    assert body["failure_code"] == "method_not_allowed"
    assert body["refund_status"] is None  # nothing was taken
    assert gateway.payments[result.payment_id].status == GatewayPaymentStatus.AUTHORIZED


async def test_card_order_paid_by_upi_is_refused_and_refunded(
    client: AsyncClient, auth: dict[str, str], gateway: FakePaymentGateway
) -> None:
    card = await add_saved_card(client, auth, gateway)
    response = await create(client, auth, {"amount_paise": 25_000, "card_id": card["id"]})
    order = response.json()
    assert order["checkout"]["method"] == "card"

    result = gateway.complete_checkout(order["checkout"]["order_id"], upi_vpa=PAYER)
    body = await verify(client, auth, order["payment"]["id"], result)

    assert body["status"] == "failed"
    assert body["failure_code"] == "card_not_allowed"
    assert body["refund_status"] == "processed"
    assert body["payer_vpa"] is None


async def test_polling_settles_a_upi_payment_the_app_never_verified(
    client: AsyncClient,
    auth: dict[str, str],
    gateway: FakePaymentGateway,
    db_session: AsyncSession,
) -> None:
    order = await upi_order(client, auth)
    # The user approved in their UPI app, but our app was closed before it could verify.
    gateway.complete_checkout(order["checkout"]["order_id"], upi_vpa=PAYER)

    body = (await client.get(f"{PAYMENTS}/{order['payment']['id']}", headers=auth)).json()

    assert body["status"] == "success"
    assert body["payer_vpa"] == PAYER
    assert ("pending", "success", "gateway_sync") in await events(
        db_session, order["payment"]["id"]
    )


@pytest.mark.parametrize(
    ("body", "why"),
    [
        (
            {
                "amount_paise": 25_000,
                "method": "upi",
                "card_id": "6f1c8d1e-5b7a-4c3e-9a2b-1d2e3f4a5b6c",
            },
            "card on UPI",
        ),
        ({"amount_paise": 25_000, "method": "card"}, "card payment without a card"),
        ({"amount_paise": 25_000}, "card is still the default"),
        ({"amount_paise": 25_000, "method": "netbanking"}, "unsupported method"),
        ({"amount_paise": 25_000, "method": "bbps"}, "not a way to pay"),
        ({"amount_paise": 99, "method": "upi"}, "below ₹1"),
        ({"amount_paise": 250.0, "method": "upi"}, "float amount"),
    ],
)
async def test_upi_requests_are_strictly_validated(
    client: AsyncClient, auth: dict[str, str], body: dict[str, Any], why: str
) -> None:
    response = await create(client, auth, body)

    assert response.status_code == 422, why


async def test_upi_amount_above_the_limit_is_refused(
    client: AsyncClient, auth: dict[str, str]
) -> None:
    response = await create(client, auth, {"amount_paise": 1_00_000_01, "method": "upi"})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "amount_too_large"


async def test_idempotency_covers_the_method(
    client: AsyncClient, auth: dict[str, str], gateway: FakePaymentGateway
) -> None:
    card = await add_saved_card(client, auth, gateway)
    key = new_idempotency_key()
    first = await create(client, auth, {"amount_paise": 25_000, "method": "upi"}, key)
    again = await create(client, auth, {"amount_paise": 25_000, "method": "upi"}, key)
    as_card = await create(client, auth, {"amount_paise": 25_000, "card_id": card["id"]}, key)

    assert first.status_code == again.status_code == 201
    assert again.json() == first.json()
    assert as_card.status_code == 409
    assert as_card.json()["error"]["code"] == "idempotency_key_reused"


async def test_upi_needs_verified_kyc(client: AsyncClient) -> None:
    body = await register(client)

    response = await create(
        client, bearer(body["tokens"]["access_token"]), {"amount_paise": 25_000, "method": "upi"}
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "kyc_required"


async def test_upi_payments_in_history_and_admin(
    client: AsyncClient,
    app: FastAPI,
    auth: dict[str, str],
    gateway: FakePaymentGateway,
    db_session: AsyncSession,
) -> None:
    card = await add_saved_card(client, auth, gateway)
    upi = await upi_order(client, auth)
    await verify(
        client,
        auth,
        upi["payment"]["id"],
        gateway.complete_checkout(upi["checkout"]["order_id"], upi_vpa=PAYER),
    )
    by_card = (await create(client, auth, {"amount_paise": 10_000, "card_id": card["id"]})).json()
    await verify(
        client,
        auth,
        by_card["payment"]["id"],
        await pay_with_card(db_session, gateway, by_card, card["id"]),
    )

    items = (await client.get(PAYMENTS, headers=auth)).json()["items"]
    assert [(i["method"], i["payer_vpa"]) for i in items] == [("card", None), ("upi", PAYER)]

    _, admin = await register_admin(client, app)
    only_upi = await client.get("/api/v1/admin/payments", headers=admin, params={"method": "upi"})
    assert only_upi.status_code == 200, only_upi.text
    assert [(i["method"], i["payer_vpa"]) for i in only_upi.json()["items"]] == [("upi", PAYER)]
    detail = await client.get(f"/api/v1/admin/payments/{upi['payment']['id']}", headers=admin)
    assert detail.json()["payer_vpa"] == PAYER

    # Support can find it by the payer's whole UPI ID, in any case, but not by a part of it.
    for query, found in ((PAYER.upper(), True), (f" {PAYER} ", True), ("@okhdfcbank", False)):
        search = await client.get("/api/v1/admin/payments", headers=admin, params={"q": query})
        assert search.status_code == 200, search.text
        expected = [upi["payment"]["id"]] if found else []
        assert [i["id"] for i in search.json()["items"]] == expected, query
