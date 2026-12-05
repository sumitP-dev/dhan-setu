import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.payments.cursor import decode_cursor, encode_cursor
from app.modules.payments.gateway.fake import FakePaymentGateway
from app.modules.payments.models import Payment
from tests.helpers import add_saved_card, bearer, make_payment, register, register_kyc_verified

PAYMENTS = "/api/v1/payments"

Headers = dict[str, str]


@pytest.fixture
def gateway(app: FastAPI) -> FakePaymentGateway:
    gateway: FakePaymentGateway = app.state.payment_gateway
    return gateway


@pytest.fixture
async def auth(client: AsyncClient, app: FastAPI) -> Headers:
    body = await register_kyc_verified(client, app)
    return bearer(body["tokens"]["access_token"])


@pytest.fixture
async def card(client: AsyncClient, auth: Headers, gateway: FakePaymentGateway) -> dict[str, Any]:
    return await add_saved_card(client, auth, gateway)


async def history(client: AsyncClient, auth: Headers, **params: Any) -> dict[str, Any]:
    response = await client.get(PAYMENTS, headers=auth, params=params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def ids(page: dict[str, Any]) -> list[str]:
    return [item["id"] for item in page["items"]]


async def test_empty_history(client: AsyncClient, auth: Headers) -> None:
    assert await history(client, auth) == {"items": [], "next_cursor": None}


async def test_lists_payments_newest_first_with_their_card(
    client: AsyncClient, auth: Headers, card: dict[str, Any], gateway: FakePaymentGateway
) -> None:
    paid = await make_payment(client, auth, gateway, card, amount_paise=1000, description="Rent")
    failed = await make_payment(client, auth, gateway, card, outcome="failed")

    page = await history(client, auth)

    assert ids(page) == [failed["id"], paid["id"]]
    assert page["next_cursor"] is None
    # The same shape as GET /payments/{id}, so the app can open one straight away.
    assert page["items"][1] == paid
    assert page["items"][1]["card"] == {"id": card["id"], "last4": "1111", "network": "visa"}
    assert page["items"][1]["description"] == "Rent"
    assert page["items"][0]["failure_message"] == (
        "The payment didn't go through. No money was taken."
    )


async def test_payments_never_taken_to_checkout_are_not_listed(
    client: AsyncClient, auth: Headers, card: dict[str, Any], gateway: FakePaymentGateway
) -> None:
    await make_payment(client, auth, gateway, card, outcome="created")
    paid = await make_payment(client, auth, gateway, card)

    assert ids(await history(client, auth)) == [paid["id"]]


async def test_filter_by_status(
    client: AsyncClient, auth: Headers, card: dict[str, Any], gateway: FakePaymentGateway
) -> None:
    paid = await make_payment(client, auth, gateway, card)
    failed = await make_payment(client, auth, gateway, card, outcome="failed")

    assert ids(await history(client, auth, status="success")) == [paid["id"]]
    assert ids(await history(client, auth, status="failed")) == [failed["id"]]
    assert ids(await history(client, auth, status="refunded")) == []


@pytest.mark.parametrize(
    "params",
    [
        {"status": "created"},  # not part of the history
        {"status": "nope"},
        {"limit": 0},
        {"limit": 51},
        {"cursor": ""},
        {"cursor": "x" * 201},
    ],
)
async def test_bad_queries_are_refused(
    client: AsyncClient, auth: Headers, params: dict[str, Any]
) -> None:
    response = await client.get(PAYMENTS, headers=auth, params=params)
    assert response.status_code == 422, response.text


async def test_pages_follow_on_without_gaps_or_repeats(
    client: AsyncClient,
    auth: Headers,
    card: dict[str, Any],
    gateway: FakePaymentGateway,
    db_session: AsyncSession,
) -> None:
    made = [(await make_payment(client, auth, gateway, card))["id"] for _ in range(5)]
    # Two made in the same instant: the id breaks the tie, so neither is skipped.
    same_time = datetime(2026, 1, 1, tzinfo=UTC)
    await db_session.execute(
        update(Payment)
        .where(Payment.id.in_([uuid.UUID(made[1]), uuid.UUID(made[2])]))
        .values(created_at=same_time)
    )
    await db_session.commit()

    seen: list[str] = []
    cursor = None
    for _ in range(3):
        params: dict[str, Any] = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        page = await history(client, auth, **params)
        assert len(page["items"]) <= 2
        seen += ids(page)
        cursor = page["next_cursor"]
        if cursor is None:
            break

    assert cursor is None
    assert sorted(seen) == sorted(made)
    assert len(seen) == len(set(seen))


async def test_a_full_last_page_has_no_next_cursor(
    client: AsyncClient, auth: Headers, card: dict[str, Any], gateway: FakePaymentGateway
) -> None:
    for _ in range(2):
        await make_payment(client, auth, gateway, card)

    assert (await history(client, auth, limit=2))["next_cursor"] is None


@pytest.mark.parametrize("cursor", ["not-a-cursor", "bm9wZQ", "MjAyNi0wMS0wMVQwMDowMDowMHxub3Bl"])
async def test_a_broken_cursor_is_refused(client: AsyncClient, auth: Headers, cursor: str) -> None:
    response = await client.get(PAYMENTS, headers=auth, params={"cursor": cursor})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_cursor"


def test_cursor_round_trip() -> None:
    when = datetime(2026, 12, 6, 1, 39, 21, 8344, tzinfo=UTC)
    payment_id = uuid.uuid4()

    assert decode_cursor(encode_cursor(when, payment_id)) == (when, payment_id)


async def test_only_your_own_payments(
    client: AsyncClient,
    app: FastAPI,
    auth: Headers,
    card: dict[str, Any],
    gateway: FakePaymentGateway,
) -> None:
    mine = await make_payment(client, auth, gateway, card)
    other = await register_kyc_verified(client, app, email="ravi@example.com", phone="9000000001")
    other_auth = bearer(other["tokens"]["access_token"])
    other_card = await add_saved_card(client, other_auth, gateway)
    theirs = await make_payment(client, other_auth, gateway, other_card)

    assert ids(await history(client, auth)) == [mine["id"]]
    assert ids(await history(client, other_auth)) == [theirs["id"]]
    # Another user's cursor only moves through your own list.
    cursor = encode_cursor(datetime(2100, 1, 1, tzinfo=UTC), uuid.UUID(theirs["id"]))
    assert ids(await history(client, auth, cursor=cursor)) == [mine["id"]]


async def test_needs_sign_in_and_verified_kyc(client: AsyncClient) -> None:
    assert (await client.get(PAYMENTS)).status_code == 401
    body = await register(client)  # phone verified, KYC not done
    response = await client.get(PAYMENTS, headers=bearer(body["tokens"]["access_token"]))
    assert response.status_code == 403
