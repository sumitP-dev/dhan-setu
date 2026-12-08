"""Development-only stand-in for Razorpay's checkout screen."""

import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from app.main import create_app
from tests.helpers import (
    bearer,
    make_settings,
    new_idempotency_key,
    register_kyc_verified,
)

CARDS = "/api/v1/cards"
PAYMENTS = "/api/v1/payments"
VERIFY = f"{CARDS}/verifications"
DEV = "/api/v1/payments/dev/checkout"

Headers = dict[str, str]


@pytest.fixture
async def auth(client: AsyncClient, app: FastAPI) -> Headers:
    body = await register_kyc_verified(client, app)
    return bearer(body["tokens"]["access_token"])


async def start(client: AsyncClient, auth: Headers) -> dict[str, Any]:
    response = await client.post(VERIFY, headers=auth | {"Idempotency-Key": uuid.uuid4().hex})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def pay(client: AsyncClient, verification: dict[str, Any], **choice: Any) -> dict[str, Any]:
    """Press a choice in the stand-in, as the app does for a card check."""
    options = verification["checkout"]
    payload = {"save_card": True, "customer_id": options["customer_id"]} | choice
    response = await client.post(f"{DEV}/{options['order_id']}", json=payload)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    assert body["order_id"] == options["order_id"]
    return body


async def complete(
    client: AsyncClient, auth: Headers, verification: dict[str, Any], result: dict[str, Any]
) -> dict[str, Any]:
    response = await client.post(
        f"{VERIFY}/{verification['id']}/complete",
        headers=auth,
        json={"payment_id": result["payment_id"], "signature": result["signature"]},
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def test_enabled_only_for_the_fake_gateway_with_debug_outside_production() -> None:
    assert make_settings().fake_checkout_enabled
    assert not make_settings(debug=False).fake_checkout_enabled
    assert not make_settings(
        payment_gateway="razorpay",
        razorpay_key_id="rzp_test_abcdefgh123456",
        razorpay_key_secret="secret",
        razorpay_webhook_secret="whsecret-0123456789abcdef",
    ).fake_checkout_enabled


def test_not_mounted_without_debug() -> None:
    app = create_app(make_settings(debug=False))
    paths = {getattr(route, "path", "") for route in app.routes}
    assert not any(path.startswith(DEV) for path in paths)


async def test_adds_the_chosen_test_card(client: AsyncClient, auth: Headers) -> None:
    verification = await start(client, auth)
    result = await pay(client, verification, card="rupay_debit")
    done = await complete(client, auth, verification, result)

    assert done["status"] == "verified"
    assert done["card"]["last4"] == "6070"
    assert done["card"]["network"] == "rupay"
    assert done["card"]["card_type"] == "debit"
    assert done["card"]["issuer"] == "State Bank of India"
    cards = (await client.get(CARDS, headers=auth)).json()
    assert [card["last4"] for card in cards] == ["6070"]


@pytest.mark.parametrize(
    ("choice", "code"),
    [
        ({"card": "prepaid"}, "card_type_not_supported"),
        ({"card": "expired"}, "card_expired"),
        ({"declined": True}, "payment_failed"),
        ({"save_card": False}, "card_not_saved"),
    ],
)
async def test_each_failure_path(
    client: AsyncClient, auth: Headers, choice: dict[str, Any], code: str
) -> None:
    verification = await start(client, auth)
    result = await pay(client, verification, **choice)
    done = await complete(client, auth, verification, result)

    assert done["status"] == "failed"
    assert done["failure_code"] == code
    assert done["failure_message"]
    assert (await client.get(CARDS, headers=auth)).json() == []


async def test_unknown_order_is_not_found(client: AsyncClient) -> None:
    response = await client.post(f"{DEV}/order_DoesNotExist1234", json={})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "order_not_found"


async def test_rejects_a_malformed_order_id(client: AsyncClient) -> None:
    response = await client.post(f"{DEV}/not-an-order", json={})
    assert response.status_code == 422


async def add_card(client: AsyncClient, auth: Headers, card: str) -> dict[str, Any]:
    verification = await start(client, auth)
    done = await complete(client, auth, verification, await pay(client, verification, card=card))
    card_body: dict[str, Any] = done["card"]
    return card_body


async def order(client: AsyncClient, auth: Headers, card_id: str) -> dict[str, Any]:
    response = await client.post(
        f"{PAYMENTS}/orders",
        headers=auth | {"Idempotency-Key": new_idempotency_key()},
        json={"amount_paise": 25_000, "card_id": card_id},
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def pay_order(
    client: AsyncClient, auth: Headers, created: dict[str, Any], **choice: Any
) -> dict[str, Any]:
    order_id = created["checkout"]["order_id"]
    result = await client.post(f"{DEV}/{order_id}", json=choice)
    assert result.status_code == 200, result.text
    response = await client.post(
        f"{PAYMENTS}/{created['payment']['id']}/verify",
        headers=auth,
        json={"payment_id": result.json()["payment_id"], "signature": result.json()["signature"]},
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_pays_with_the_chosen_saved_card(client: AsyncClient, auth: Headers) -> None:
    card = await add_card(client, auth, "visa_credit")
    paid = await pay_order(client, auth, await order(client, auth, card["id"]), saved_card="chosen")

    assert paid["status"] == "success"
    assert paid["card"]["id"] == card["id"]


async def test_pays_with_a_saved_card_after_the_server_restarted(
    app: FastAPI, client: AsyncClient, auth: Headers
) -> None:
    card = await add_card(client, auth, "rupay_debit")
    # The fake keeps tokens in memory: a restart forgets them, the database doesn't.
    app.state.payment_gateway.tokens.clear()

    paid = await pay_order(client, auth, await order(client, auth, card["id"]), saved_card="chosen")

    assert paid["status"] == "success"
    assert paid["card"]["last4"] == "6070"


@pytest.mark.parametrize("has_second_card", [True, False])
async def test_another_saved_card_is_refused_and_refunded(
    client: AsyncClient, auth: Headers, has_second_card: bool
) -> None:
    card = await add_card(client, auth, "visa_credit")
    if has_second_card:
        await add_card(client, auth, "rupay_debit")
    paid = await pay_order(client, auth, await order(client, auth, card["id"]), saved_card="other")

    assert paid["status"] == "failed"
    assert paid["failure_code"] == "card_not_allowed"
    assert paid["refund_status"] is not None


async def test_a_declined_saved_card_payment_fails(client: AsyncClient, auth: Headers) -> None:
    card = await add_card(client, auth, "visa_credit")
    paid = await pay_order(
        client, auth, await order(client, auth, card["id"]), saved_card="chosen", declined=True
    )
    assert paid["status"] == "failed"
    assert paid["failure_code"] == "payment_failed"


async def upi_order(client: AsyncClient, auth: Headers) -> dict[str, Any]:
    response = await client.post(
        f"{PAYMENTS}/orders",
        headers=auth | {"Idempotency-Key": new_idempotency_key()},
        json={"amount_paise": 25_000, "method": "upi"},
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_pays_by_upi(client: AsyncClient, auth: Headers) -> None:
    paid = await pay_order(client, auth, await upi_order(client, auth), upi_vpa="asha@okhdfcbank")

    assert paid["status"] == "success"
    assert paid["method"] == "upi"
    assert paid["payer_vpa"] == "asha@okhdfcbank"


async def test_a_declined_upi_payment_fails(client: AsyncClient, auth: Headers) -> None:
    paid = await pay_order(
        client, auth, await upi_order(client, auth), upi_vpa="asha@okhdfcbank", declined=True
    )

    assert paid["status"] == "failed"
    assert paid["failure_code"] == "payment_failed"


async def test_paying_a_upi_order_by_card_is_refused(client: AsyncClient, auth: Headers) -> None:
    paid = await pay_order(client, auth, await upi_order(client, auth), card="visa_credit")

    assert paid["status"] == "failed"
    assert paid["failure_code"] == "method_not_allowed"
    assert paid["refund_status"] == "processed"


@pytest.mark.parametrize(
    "vpa", ["no-at-sign", "a@", "@bank", "x@b4nk", "a b@bank", "a" * 65 + "@bank"]
)
async def test_upi_id_must_look_like_one(client: AsyncClient, auth: Headers, vpa: str) -> None:
    created = await upi_order(client, auth)

    response = await client.post(f"{DEV}/{created['checkout']['order_id']}", json={"upi_vpa": vpa})

    assert response.status_code == 422
