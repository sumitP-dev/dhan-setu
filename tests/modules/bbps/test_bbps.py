"""Bill payments: fetch a bill, pay it by card or UPI, then the biller is paid."""

import json
import uuid
from datetime import timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import utcnow
from app.modules.bbps.models import BillFetch
from app.modules.bbps.provider.fake import FakeBbpsProvider
from app.modules.payments.gateway.base import GatewayPaymentStatus
from app.modules.payments.gateway.fake import CheckoutResult, FakePaymentGateway
from tests.helpers import (
    add_saved_card,
    bearer,
    make_settings,
    new_idempotency_key,
    register,
    register_kyc_verified,
)
from tests.modules.payments.test_payments import events, pay_with_card

BBPS = "/api/v1/bbps"
POWER = "TESTELEC00KA01"  # Karnataka Power (Test): one 10-digit account_id
DTH = "TESTDTH000IN01"  # SkyView DTH (Test): no bills; the user picks an amount
PAYER = "asha.verma@okhdfcbank"
Auth = dict[str, str]


@pytest.fixture
def gateway(app: FastAPI) -> FakePaymentGateway:
    gateway: FakePaymentGateway = app.state.payment_gateway
    return gateway


@pytest.fixture
def provider(app: FastAPI) -> FakeBbpsProvider:
    provider: FakeBbpsProvider = app.state.bbps_provider
    return provider


@pytest.fixture
async def auth(client: AsyncClient, app: FastAPI) -> Auth:
    body = await register_kyc_verified(client, app)
    return bearer(body["tokens"]["access_token"])


async def fetch(client: AsyncClient, auth: Auth, account: str = "1234567890") -> Response:
    return await client.post(
        f"{BBPS}/bills/fetch",
        headers=auth,
        json={"biller_id": POWER, "params": {"account_id": account}},
    )


async def fetched(client: AsyncClient, auth: Auth, account: str = "1234567890") -> dict[str, Any]:
    response = await fetch(client, auth, account)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def start(
    client: AsyncClient, auth: Auth, body: dict[str, Any], key: str | None = None
) -> Response:
    return await client.post(
        f"{BBPS}/payments",
        headers=auth | {"Idempotency-Key": key or new_idempotency_key()},
        json=body,
    )


async def started(client: AsyncClient, auth: Auth, body: dict[str, Any]) -> dict[str, Any]:
    response = await start(client, auth, body)
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


async def verify(
    client: AsyncClient, auth: Auth, created: dict[str, Any], result: CheckoutResult
) -> dict[str, Any]:
    response = await client.post(
        f"{BBPS}/payments/{created['bill_payment']['id']}/verify",
        headers=auth,
        json={"payment_id": result.payment_id, "signature": result.signature},
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def pay_by_upi(
    client: AsyncClient,
    auth: Auth,
    gateway: FakePaymentGateway,
    account: str = "1234567890",
    **checkout: Any,
) -> dict[str, Any]:
    bill = await fetched(client, auth, account)
    created = await started(client, auth, {"bill_id": bill["id"], "method": "upi"})
    result = gateway.complete_checkout(created["checkout"]["order_id"], upi_vpa=PAYER, **checkout)
    return await verify(client, auth, created, result)


async def get(client: AsyncClient, auth: Auth, bill_payment_id: str) -> dict[str, Any]:
    response = await client.get(f"{BBPS}/payments/{bill_payment_id}", headers=auth)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


# ---- Billers


async def test_categories_and_billers(client: AsyncClient, auth: Auth) -> None:
    categories = (await client.get(f"{BBPS}/categories", headers=auth)).json()
    assert categories[0] == {"id": "electricity", "name": "Electricity", "biller_count": 3}
    assert {c["id"] for c in categories} == {
        "electricity",
        "mobile_postpaid",
        "broadband",
        "dth",
        "gas",
        "water",
    }

    power = (await client.get(f"{BBPS}/billers?category=electricity", headers=auth)).json()
    assert [b["name"] for b in power["items"]] == [
        "Delhi Power (Test)",
        "Karnataka Power (Test)",
        "Mumbai Electric (Test)",
    ]
    found = (await client.get(f"{BBPS}/billers?q=skyview", headers=auth)).json()["items"]
    assert [b["id"] for b in found] == [DTH]
    assert found[0]["fetch_supported"] is False
    assert found[0]["min_amount_paise"] == 10_000

    one = (await client.get(f"{BBPS}/billers/{POWER}", headers=auth)).json()
    assert one["params"] == [
        {
            "key": "account_id",
            "label": "Account ID",
            "pattern": "^[0-9]{10}$",
            "hint": "10 digits, on your bill",
        }
    ]
    assert one["region"] == "Karnataka"


@pytest.mark.parametrize(
    ("path", "code"),
    [("/billers/NOPE000000", 404), ("/billers/bad-id", 422), ("/billers?category=x", 422)],
)
async def test_unknown_billers(client: AsyncClient, auth: Auth, path: str, code: int) -> None:
    response = await client.get(f"{BBPS}{path}", headers=auth)
    assert response.status_code == code, response.text


async def test_bills_need_a_verified_kyc(client: AsyncClient) -> None:
    body = await register(client)
    headers = bearer(body["tokens"]["access_token"])
    response = await client.get(f"{BBPS}/categories", headers=headers)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "kyc_required"
    assert (await client.get(f"{BBPS}/categories")).status_code == 401


# ---- Fetching a bill


async def test_fetch_a_bill(client: AsyncClient, auth: Auth, db_session: AsyncSession) -> None:
    bill = await fetched(client, auth, " 1234567890 ")

    assert bill["biller_name"] == "Karnataka Power (Test)"
    assert bill["category"] == "electricity"
    assert bill["params"] == {"account_id": "1234567890"}  # trimmed
    assert 20_000 <= bill["amount_paise"] < 5_00_000
    assert bill["customer_name"] == "Test Customer"
    assert bill["due_date"] > bill["bill_date"]
    row = await db_session.scalar(select(BillFetch).where(BillFetch.id == uuid.UUID(bill["id"])))
    assert row is not None
    assert row.provider_reference.startswith("FETCH")
    # The same account always owes the same (test) amount.
    assert (await fetched(client, auth))["amount_paise"] == bill["amount_paise"]


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({"account_id": "12345"}, "invalid_bill_details"),
        ({"account_id": "12345678ab"}, "invalid_bill_details"),
        ({"consumer_number": "1234567890"}, "invalid_bill_details"),
        ({"account_id": "1234567890", "extra": "1"}, "invalid_bill_details"),
    ],
)
async def test_bad_account_details(
    client: AsyncClient, auth: Auth, params: dict[str, str], code: str
) -> None:
    response = await client.post(
        f"{BBPS}/bills/fetch", headers=auth, json={"biller_id": POWER, "params": params}
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == code


async def test_fetch_says_why_there_is_no_bill(client: AsyncClient, auth: Auth) -> None:
    unknown = await fetch(client, auth, "1234560000")
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "bill_account_not_found"
    nothing_due = await fetch(client, auth, "1234561111")
    assert nothing_due.status_code == 422
    assert nothing_due.json()["error"]["code"] == "no_bill_due"


async def test_billers_without_bills_cannot_be_fetched(client: AsyncClient, auth: Auth) -> None:
    response = await client.post(
        f"{BBPS}/bills/fetch",
        headers=auth,
        json={"biller_id": DTH, "params": {"subscriber_id": "1234567890"}},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "bill_fetch_not_supported"


async def test_fetches_are_rate_limited(app: FastAPI, client: AsyncClient, auth: Auth) -> None:
    app.state.settings.bill_fetches_per_hour = 2
    for _ in range(2):
        await fetched(client, auth)
    response = await fetch(client, auth)
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "bill_fetch_rate_limited"


async def test_provider_down(client: AsyncClient, auth: Auth, provider: FakeBbpsProvider) -> None:
    provider.available = False
    response = await fetch(client, auth)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "bbps_unavailable"
    assert (await client.get(f"{BBPS}/categories", headers=auth)).status_code == 503


# ---- Paying a bill


async def test_pay_a_bill_by_upi(
    client: AsyncClient,
    auth: Auth,
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
) -> None:
    bill = await fetched(client, auth)
    created = await started(client, auth, {"bill_id": bill["id"], "method": "upi"})

    assert created["checkout"]["method"] == "upi"
    assert created["checkout"]["customer_id"] == ""
    pending = created["bill_payment"]
    assert pending["status"] == "awaiting_payment"
    assert pending["amount_paise"] == bill["amount_paise"]
    assert pending["payment"]["amount_paise"] == bill["amount_paise"]
    assert pending["payment"]["description"] == "Karnataka Power (Test)"
    assert pending["bill_number"] == bill["bill_number"]
    assert provider.payments == {}  # nobody is paid before the user pays

    result = gateway.complete_checkout(created["checkout"]["order_id"], upi_vpa=PAYER)
    paid = await verify(client, auth, created, result)

    assert paid["status"] == "success"
    assert paid["bbps_txn_ref"].startswith("TEST")
    assert paid["completed_at"] is not None
    assert paid["failure_code"] is None
    assert paid["payment"]["status"] == "success"
    assert paid["payment"]["payer_vpa"] == PAYER
    [sent] = provider.payments.values()
    assert sent.request.reference == uuid.UUID(paid["id"]).hex
    assert sent.request.amount_paise == bill["amount_paise"]
    # Asking again changes nothing and pays nobody twice.
    again = await verify(client, auth, created, result)
    assert again["bbps_txn_ref"] == paid["bbps_txn_ref"]
    assert (await get(client, auth, paid["id"]))["status"] == "success"
    assert len(provider.payments) == 1


async def test_pay_a_bill_with_a_saved_card(
    client: AsyncClient, auth: Auth, gateway: FakePaymentGateway, db_session: AsyncSession
) -> None:
    card = await add_saved_card(client, auth, gateway)
    bill = await fetched(client, auth)
    created = await started(
        client, auth, {"bill_id": bill["id"], "method": "card", "card_id": card["id"]}
    )
    assert created["checkout"]["method"] == "card"
    assert created["checkout"]["customer_id"].startswith("cust_")

    result = await pay_with_card(db_session, gateway, created, card["id"])
    paid = await verify(client, auth, created, result)

    assert paid["status"] == "success"
    assert paid["payment"]["card"]["id"] == card["id"]


async def test_retrying_with_the_same_key(
    client: AsyncClient, auth: Auth, gateway: FakePaymentGateway
) -> None:
    bill = await fetched(client, auth)
    body = {"bill_id": bill["id"], "method": "upi"}
    key = new_idempotency_key()
    first = await start(client, auth, body, key)
    again = await start(client, auth, body, key)

    assert first.status_code == again.status_code == 201
    assert first.json()["bill_payment"]["id"] == again.json()["bill_payment"]["id"]
    assert first.json()["checkout"] == again.json()["checkout"]

    other = await fetched(client, auth, "9876543210")
    reused = await start(client, auth, {"bill_id": other["id"], "method": "upi"}, key)
    assert reused.status_code == 409
    assert reused.json()["error"]["code"] == "idempotency_key_reused"


async def test_the_biller_refuses_and_the_user_is_refunded(
    client: AsyncClient,
    auth: Auth,
    gateway: FakePaymentGateway,
    db_session: AsyncSession,
) -> None:
    paid = await pay_by_upi(client, auth, gateway, "1234562222")

    assert paid["status"] == "failed"
    assert paid["failure_code"] == "biller_declined"
    assert paid["failure_message"] == (
        "The biller didn't accept this payment. Your money is being refunded."
    )
    assert paid["bbps_txn_ref"] is None
    assert paid["payment"]["status"] == "refunded"
    assert paid["payment"]["refund_status"] == "processed"
    assert (await events(db_session, paid["payment"]["id"]))[-1] == (
        "success",
        "refunded",
        "biller_declined",
    )


async def test_a_pending_biller_confirms_later(
    client: AsyncClient, auth: Auth, gateway: FakePaymentGateway
) -> None:
    paid = await pay_by_upi(client, auth, gateway, "1234563333")
    assert paid["status"] == "processing"
    assert paid["payment"]["status"] == "success"

    later = await get(client, auth, paid["id"])
    assert later["status"] == "success"
    assert later["bbps_txn_ref"].startswith("TEST")


async def test_the_provider_is_down_when_paying_the_biller(
    client: AsyncClient,
    auth: Auth,
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
) -> None:
    bill = await fetched(client, auth)
    created = await started(client, auth, {"bill_id": bill["id"], "method": "upi"})
    provider.available = False
    paid = await verify(
        client,
        auth,
        created,
        gateway.complete_checkout(created["checkout"]["order_id"], upi_vpa=PAYER),
    )
    # The money is in; the biller hasn't been told. It stays processing, never failed.
    assert paid["status"] == "processing"
    assert paid["payment"]["status"] == "success"
    assert (await get(client, auth, paid["id"]))["status"] == "processing"

    provider.available = True
    done = await get(client, auth, paid["id"])
    assert done["status"] == "success"
    assert len(provider.payments) == 1


async def test_a_failed_payment_pays_nobody(
    client: AsyncClient,
    auth: Auth,
    gateway: FakePaymentGateway,
    provider: FakeBbpsProvider,
) -> None:
    paid = await pay_by_upi(client, auth, gateway, status=GatewayPaymentStatus.FAILED)

    assert paid["status"] == "failed"
    assert paid["failure_code"] == "payment_failed"
    assert paid["payment"]["status"] == "failed"
    assert paid["payment"]["refund_status"] is None
    assert provider.payments == {}


async def test_a_bill_is_paid_once(
    client: AsyncClient, auth: Auth, gateway: FakePaymentGateway
) -> None:
    bill = await fetched(client, auth)
    # Two orders for one bill (e.g. the user switched from card to UPI), both paid.
    first = await started(client, auth, {"bill_id": bill["id"], "method": "upi"})
    second = await started(client, auth, {"bill_id": bill["id"], "method": "upi"})
    one = await verify(
        client,
        auth,
        first,
        gateway.complete_checkout(first["checkout"]["order_id"], upi_vpa=PAYER),
    )
    two = await verify(
        client,
        auth,
        second,
        gateway.complete_checkout(second["checkout"]["order_id"], upi_vpa=PAYER),
    )

    assert one["status"] == "success"
    assert two["status"] == "failed"
    assert two["failure_code"] == "bill_already_paid"
    assert two["payment"]["status"] == "refunded"
    # And once it's paid, no new payment can start.
    third = await start(client, auth, {"bill_id": bill["id"], "method": "upi"})
    assert third.status_code == 409
    assert third.json()["error"]["code"] == "bill_already_paid"


async def test_an_old_bill_must_be_fetched_again(
    client: AsyncClient, auth: Auth, db_session: AsyncSession
) -> None:
    bill = await fetched(client, auth)
    await db_session.execute(
        update(BillFetch)
        .where(BillFetch.id == uuid.UUID(bill["id"]))
        .values(expires_at=utcnow() - timedelta(seconds=1))
    )
    await db_session.commit()
    response = await start(client, auth, {"bill_id": bill["id"], "method": "upi"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "bill_expired"


async def test_someone_elses_bill(client: AsyncClient, app: FastAPI, auth: Auth) -> None:
    bill = await fetched(client, auth)
    other = await register_kyc_verified(client, app, email="ravi@example.com", phone="9123456780")
    response = await start(
        client,
        bearer(other["tokens"]["access_token"]),
        {"bill_id": bill["id"], "method": "upi"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "bill_not_found"


async def test_recharge_a_biller_that_sends_no_bill(
    client: AsyncClient, auth: Auth, gateway: FakePaymentGateway
) -> None:
    body = {
        "method": "upi",
        "biller_id": DTH,
        "params": {"subscriber_id": "1234567890"},
        "amount_paise": 30_000,
    }
    created = await started(client, auth, body)
    assert created["bill_payment"]["amount_paise"] == 30_000
    assert created["bill_payment"]["bill_number"] is None
    paid = await verify(
        client,
        auth,
        created,
        gateway.complete_checkout(created["checkout"]["order_id"], upi_vpa=PAYER),
    )
    assert paid["status"] == "success"
    # Recharging again is fine: there's no bill to pay twice.
    assert (await start(client, auth, body)).status_code == 201


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"biller_id": DTH, "params": {"subscriber_id": "1234567890"}, "amount_paise": 99_99},
         "amount_out_of_range"),
        ({"biller_id": DTH, "params": {"subscriber_id": "123"}, "amount_paise": 30_000},
         "invalid_bill_details"),
        ({"biller_id": POWER, "params": {"account_id": "1234567890"}, "amount_paise": 30_000},
         "bill_fetch_required"),
        ({"biller_id": "NOPE000000", "params": {"a1": "1"}, "amount_paise": 30_000},
         "biller_not_found"),
    ],
)  # fmt: skip
async def test_bad_recharges(
    client: AsyncClient, auth: Auth, body: dict[str, Any], code: str
) -> None:
    response = await start(client, auth, {"method": "upi"} | body)
    assert response.json()["error"]["code"] == code, response.text


@pytest.mark.parametrize(
    "body",
    [
        {"method": "upi"},  # nothing to pay
        {"method": "card", "bill_id": str(uuid.uuid4())},  # no card
        {"method": "upi", "bill_id": str(uuid.uuid4()), "card_id": str(uuid.uuid4())},
        {"method": "upi", "bill_id": str(uuid.uuid4()), "amount_paise": 100},  # both ways
        {"method": "upi", "biller_id": DTH, "params": {"subscriber_id": "1"}},  # no amount
        {"method": "upi", "biller_id": DTH, "params": {}, "amount_paise": 100},
        {"method": "upi", "biller_id": DTH, "params": {"x": "1\n"}, "amount_paise": 100},
        {"method": "upi", "biller_id": DTH, "params": {"x": "1"}, "amount_paise": 100.0},
    ],
)
async def test_bad_payment_requests(client: AsyncClient, auth: Auth, body: dict[str, Any]) -> None:
    assert (await start(client, auth, body)).status_code == 422


async def test_paying_needs_an_idempotency_key(client: AsyncClient, auth: Auth) -> None:
    bill = await fetched(client, auth)
    response = await client.post(
        f"{BBPS}/payments", headers=auth, json={"bill_id": bill["id"], "method": "upi"}
    )
    assert response.status_code == 422


# ---- Without the app: the payment webhook


async def test_the_webhook_pays_the_biller(
    client: AsyncClient, auth: Auth, gateway: FakePaymentGateway
) -> None:
    bill = await fetched(client, auth)
    created = await started(client, auth, {"bill_id": bill["id"], "method": "upi"})
    order_id = created["checkout"]["order_id"]
    gateway.complete_checkout(order_id, upi_vpa=PAYER)  # the app never calls verify

    body = json.dumps(
        {
            "entity": "event",
            "event": "payment.captured",
            "payload": {"payment": {"entity": {"id": "pay_x", "order_id": order_id}}},
        }
    ).encode()
    response = await client.post(
        "/api/v1/webhooks/razorpay",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": gateway.sign_webhook(body),
            "X-Razorpay-Event-Id": f"evt_{uuid.uuid4().hex[:14]}",
        },
    )
    assert response.status_code == 200, response.text

    paid = await get(client, auth, created["bill_payment"]["id"])
    assert paid["status"] == "success"
    assert paid["payment"]["status"] == "success"


# ---- History


async def test_bill_payment_history(
    client: AsyncClient, auth: Auth, gateway: FakePaymentGateway
) -> None:
    first = await pay_by_upi(client, auth, gateway)
    second = await pay_by_upi(client, auth, gateway, "9876543210")
    bill = await fetched(client, auth, "5555555555")
    await started(client, auth, {"bill_id": bill["id"], "method": "upi"})  # never paid

    page = (await client.get(f"{BBPS}/payments?limit=1", headers=auth)).json()
    assert [item["id"] for item in page["items"]] == [second["id"]]
    rest = (
        await client.get(f"{BBPS}/payments?limit=5&cursor={page['next_cursor']}", headers=auth)
    ).json()
    assert [item["id"] for item in rest["items"]] == [first["id"]]
    assert rest["next_cursor"] is None
    assert rest["items"][0]["payment"]["payer_vpa"] == PAYER


async def test_unknown_bill_payment(client: AsyncClient, auth: Auth) -> None:
    response = await client.get(f"{BBPS}/payments/{uuid.uuid4()}", headers=auth)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "bill_payment_not_found"


# ---- Settings


def test_the_fake_provider_is_refused_in_production() -> None:
    production = {
        "environment": "production",
        "payment_gateway": "razorpay",
        "razorpay_key_id": "rzp_live_abc123",
        "razorpay_key_secret": "live-key-secret",
        "razorpay_webhook_secret": "live-webhook-secret",
        "public_base_url": "https://api.dhansetu.example",
        "kyc_provider": "none",
        "bank_verification_provider": "none",
        "payout_provider": "none",
    }
    with pytest.raises(ValueError, match="BBPS_PROVIDER=fake"):
        make_settings(**production, bbps_provider="fake")
    assert make_settings(**production, bbps_provider="none").bbps_provider == "none"


@pytest.mark.parametrize("settings", [make_settings(bbps_provider="none")])
async def test_no_provider_means_no_bill_payments(client: AsyncClient, auth: Auth) -> None:
    response = await client.get(f"{BBPS}/categories", headers=auth)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "bbps_unavailable"
